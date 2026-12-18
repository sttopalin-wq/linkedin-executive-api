import asyncio
import re
import uuid
from typing import Any

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.company import (
    choose_company_candidate,
    company_search_items,
    company_variants,
    position_company_matches,
)
from app.config import LEADERSHIP_KEYWORDS, LEADERSHIP_STOP_WORDS, Settings
from app.harvest import HarvestAPIError, HarvestClient
from app.location import is_rf_cis_location
from app.schemas import Contacts, Employee, EmployeesResponse

logger = structlog.get_logger(__name__)

_EMAIL_PATTERN = re.compile(
    r"\b[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+\b",
    re.IGNORECASE,
)
_TELEGRAM_URL_PATTERN = re.compile(
    r"(?:https?://)?(?:www\.)?t\.me/([A-Za-z0-9_]{1,32})",
    re.IGNORECASE,
)
_TELEGRAM_AT_PATTERN = re.compile(
    r"(?<![\w.+-])@([A-Za-z][A-Za-z0-9_]{0,31})(?![\w.-]*@)",
)


def is_leadership_title(title: str) -> bool:
    normalized = title.casefold()
    if any(stop_word in normalized for stop_word in LEADERSHIP_STOP_WORDS):
        return False
    return any(keyword in normalized for keyword in LEADERSHIP_KEYWORDS)


def extract_email(text: str | None) -> str | None:
    if not text:
        return None
    match = _EMAIL_PATTERN.search(text)
    return match.group(0) if match else None


def extract_telegram(text: str | None) -> str | None:
    if not text:
        return None
    url_match = _TELEGRAM_URL_PATTERN.search(text)
    if url_match:
        return f"@{url_match.group(1)}"
    at_match = _TELEGRAM_AT_PATTERN.search(text)
    return f"@{at_match.group(1)}" if at_match else None


def _as_dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _location_text(value: Any) -> str | None:
    # HarvestAPI returns location as a single object in live payloads, while
    # older fixtures and some endpoints wrap it in a list.
    locations = [value] if isinstance(value, dict) else _as_dict_list(value)
    if not locations:
        return None
    text = locations[0].get("linkedinText")
    return text.strip() if isinstance(text, str) and text.strip() else None


def _matching_position(
    raw_positions: Any,
    query_variants: list[str],
    found_company_name: str | None,
    company_linkedin_url: str | None,
) -> dict[str, Any] | None:
    for position in _as_dict_list(raw_positions):
        title = position.get("title")
        if not isinstance(title, str) or not title.strip():
            continue
        if not position_company_matches(
            company_name=position.get("companyName") if isinstance(position.get("companyName"), str) else None,
            company_url=position.get("companyLinkedinUrl")
            if isinstance(position.get("companyLinkedinUrl"), str)
            else None,
            target_company_url=company_linkedin_url,
            query_variants=query_variants,
            found_company_name=found_company_name,
        ):
            continue
        if is_leadership_title(title):
            return position
    return None


def _employee_from_lead(
    item: dict[str, Any],
    query_variants: list[str],
    found_company_name: str | None,
    company_linkedin_url: str | None,
) -> Employee | None:
    linkedin_url = item.get("linkedinUrl")
    if not isinstance(linkedin_url, str) or not linkedin_url.strip():
        return None

    first_name = item.get("firstName")
    last_name = item.get("lastName")
    names = [part.strip() for part in (first_name, last_name) if isinstance(part, str) and part.strip()]
    full_name = " ".join(names)
    if not full_name or full_name.casefold() == "linkedin member":
        return None

    position = _matching_position(
        item.get("currentPositions"),
        query_variants,
        found_company_name,
        company_linkedin_url,
    )
    if position is None:
        return None

    description = position.get("description")
    description_text = description if isinstance(description, str) else None
    title = position.get("title")
    if not isinstance(title, str):
        return None

    return Employee(
        full_name=full_name,
        position=title.strip(),
        is_current=True,
        linkedin_url=linkedin_url.strip(),
        location=_location_text(item.get("location")),
        contacts=Contacts(
            email=extract_email(description_text),
            phone=None,
            telegram=extract_telegram(description_text),
            website=None,
        ),
    )


LEADERSHIP_SENIORITY_IDS = "130,210,220,300,310,320"


def _has_next_page(payload: Any, page: int) -> bool:
    pagination = payload.get("pagination") if isinstance(payload, dict) else None
    if not isinstance(pagination, dict):
        return True
    has_next = pagination.get("hasNextPage")
    if isinstance(has_next, bool):
        return has_next
    total_pages = pagination.get("totalPages")
    if isinstance(total_pages, int) and total_pages > 0:
        return page < total_pages
    return True


def _lead_items(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("elements", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    raise HarvestAPIError(502, "HarvestAPI returned an unexpected lead-search response.")


def _quality_score(item: dict[str, Any]) -> float:
    value = item.get("qualityScore")
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("-inf")


def _email_from_profile(emails: Any) -> str | None:
    if not isinstance(emails, list):
        return None
    available = [
        item
        for item in emails
        if isinstance(item, dict)
        and isinstance(item.get("email"), str)
        and item["email"].strip()
    ]
    if not available:
        return None
    # Live payloads may omit `deliverable` and instead mark risky addresses via
    # `status: "risky"` / `catchAllDomain: true` (see HarvestAPI EmailDetail).
    deliverable = [item for item in available if item.get("deliverable") is True]
    if deliverable:
        selected = max(deliverable, key=_quality_score)
    else:
        trusted = [
            item
            for item in available
            if str(item.get("status") or "").casefold() not in ("risky", "invalid", "undeliverable")
        ]
        selected = max(trusted or available, key=_quality_score)
    return selected["email"].strip()


def _profile_websites(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


async def _enrich_employee(employee: Employee, harvest: HarvestClient) -> Employee:
    # HarvestAPI quirks verified live: the documented profile parameter is
    # `query` (an undocumented `url` alias succeeds but findEmail is silently
    # ignored), and `main=true` also suppresses email search (the response is
    # billed as linkedinProfileShort with empty emails). Only `query` +
    # `findEmail=true` returns the linkedinProfileWithEmail result.
    payload = await harvest.get_json(
        "/linkedin/profile",
        params={
            "query": employee.linkedin_url,
            "findEmail": "true",
        },
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("element"), dict):
        raise HarvestAPIError(502, "HarvestAPI returned an unexpected profile response.")

    profile = payload["element"]
    websites = _profile_websites(profile.get("websites"))
    selected_email = _email_from_profile(profile.get("emails"))
    selected_telegram = next(
        (telegram for site in websites if (telegram := extract_telegram(site)) is not None),
        None,
    )
    contacts = employee.contacts.model_copy(
        update={
            "email": selected_email or employee.contacts.email,
            "website": websites[0] if websites else employee.contacts.website,
            "telegram": selected_telegram or employee.contacts.telegram,
        }
    )
    return employee.model_copy(update={"contacts": contacts})


async def _company_match(
    company: str,
    variants: list[str],
    harvest: HarvestClient,
) -> tuple[str, str | None]:
    candidates: list[dict[str, Any]] = []
    for variant in variants:
        payload = await harvest.get_json(
            "/linkedin/company-search",
            params={"search": variant},
        )
        candidates.extend(company_search_items(payload))
        # Stop early only on a near-exact hit: a loose match for the original
        # (e.g. Cyrillic) variant must not shadow a better match for the transliteration.
        found_name, found_url = choose_company_candidate(variants, candidates, min_score=0.95)
        if found_name and found_url:
            return found_name, found_url
    found_name, found_url = choose_company_candidate(variants, candidates)
    return found_name or company, found_url



async def _read_cache(redis: Redis, key: str) -> EmployeesResponse | None:
    try:
        cached_value = await redis.get(key)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("redis_cache_read_failed", error_type=type(exc).__name__)
        return None
    if cached_value is None:
        return None
    if isinstance(cached_value, bytes):
        cached_value = cached_value.decode("utf-8", errors="replace")
    try:
        return EmployeesResponse.model_validate_json(cached_value)
    except (ValidationError, ValueError):
        logger.warning("redis_cache_entry_invalid")
        try:
            await redis.delete(key)
        except (RedisError, OSError, TimeoutError):
            pass
        return None


async def _write_cache(redis: Redis, key: str, response: EmployeesResponse, ttl: int) -> None:
    try:
        await redis.set(key, response.model_dump_json(), ex=ttl)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("redis_cache_write_failed", error_type=type(exc).__name__)


def employee_cache_key(company: str, limit: int, find_email: bool, rf_cis_only: bool) -> str:
    return (
        f"emp:{company.strip().lower()}:{limit}:{str(find_email).lower()}"
        f":rf_cis_only={str(rf_cis_only).lower()}"
    )


async def search_employees(
    *,
    company: str,
    limit: int,
    find_email: bool,
    force_refresh: bool,
    redis: Redis,
    harvest: HarvestClient,
    settings: Settings,
) -> EmployeesResponse:
    normalized_company = company.strip()
    key = employee_cache_key(normalized_company, limit, find_email, settings.rf_cis_only)
    if not force_refresh:
        cached = await _read_cache(redis, key)
        if cached is not None:
            logger.info("employee_search_cache_hit", limit=limit, find_email=find_email)
            return cached.model_copy(update={"cached": True})

    variants = company_variants(normalized_company)
    found_company, company_linkedin_url = await _company_match(normalized_company, variants, harvest)
    matched_query_names = list(dict.fromkeys([*variants, found_company]))
    partial = False
    employees: list[Employee] = []
    seen_profiles: set[str] = set()
    skipped_by_location = 0

    session_id = str(uuid.uuid4())
    for page in range(1, settings.lead_max_pages + 1):
        payload = await harvest.get_json(
            "/linkedin/lead-search",
            params={
                "currentCompanies": company_linkedin_url or normalized_company,
                # 130 Strategic, 210 Experienced Manager, 220 Director, 300 VP, 310 CXO, 320 Owner/Partner
                "seniorityLevelIds": LEADERSHIP_SENIORITY_IDS,
                "page": str(page),
                "sessionId": session_id,
            },
        )
        items = _lead_items(payload)
        for item in items:
            employee = _employee_from_lead(
                item,
                matched_query_names,
                found_company,
                company_linkedin_url,
            )
            if employee is None:
                continue
            if settings.rf_cis_only and not is_rf_cis_location(employee.location):
                skipped_by_location += 1
                continue
            profile_key = employee.linkedin_url.rstrip("/").casefold()
            if profile_key in seen_profiles:
                continue
            seen_profiles.add(profile_key)
            employees.append(employee)
            if len(employees) >= limit:
                break
        if len(employees) >= limit or not items or not _has_next_page(payload, page):
            break

    if find_email and employees:
        results = await asyncio.gather(
            *(_enrich_employee(employee, harvest) for employee in employees),
            return_exceptions=True,
        )
        enriched: list[Employee] = []
        failures: list[BaseException] = []
        for employee, result in zip(employees, results):
            if isinstance(result, BaseException):
                failures.append(result)
                enriched.append(employee)
            else:
                enriched.append(result)
        if failures:
            if len(failures) == len(results):
                first = failures[0]
                if isinstance(first, HarvestAPIError):
                    raise first
                raise HarvestAPIError(502, "HarvestAPI profile enrichment failed.") from first
            partial = True
            logger.warning("profile_enrichment_partial", failed=len(failures), total=len(results))
        employees = enriched

    response = EmployeesResponse(
        company_query=normalized_company,
        company_found=found_company,
        cached=False,
        total_found=len(employees),
        employees=employees,
    )
    if not partial:
        await _write_cache(redis, key, response, settings.cache_ttl_seconds)
    logger.info(
        "employee_search_completed",
        total_found=response.total_found,
        find_email=find_email,
        skipped_by_location=skipped_by_location,
    )
    return response
