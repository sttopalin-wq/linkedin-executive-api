import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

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
from app.schemas import Contacts, Employee, EmployeesResponse, ProfileEnrichment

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


def normalize_profile_url(url: str) -> str:
    """Canonical cache identity of a LinkedIn profile URL (scheme, host, case, query, slash)."""
    parts = [p for p in urlparse(url.strip()).path.split("/") if p]
    slug = parts[1] if len(parts) >= 2 and parts[0].lower() == "in" else "/".join(parts)
    return f"https://www.linkedin.com/in/{slug.casefold()}"


def company_cache_slug(company_url: str | None, company: str) -> str:
    if company_url:
        match = re.search(r"/company/([^/?#]+)", company_url)
        return match.group(1).casefold() if match else company_url.rstrip("/").casefold()
    return company.strip().casefold()


def _first_text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _profile_location(value: Any) -> str | None:
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        text = _first_text(value.get("linkedinText"))
        if text:
            return text
        parsed = value.get("parsed")
        return _first_text(parsed.get("text")) if isinstance(parsed, dict) else None
    return None


def _profile_enrichment(profile: dict[str, Any], requested_url: str) -> ProfileEnrichment:
    websites = _profile_websites(profile.get("websites"))
    names = [n for n in (_first_text(profile.get("firstName")), _first_text(profile.get("lastName"))) if n]
    position = company = None
    for current in _as_dict_list(profile.get("currentPosition")):
        position = _first_text(current.get("position")) or _first_text(current.get("title"))
        company = _first_text(current.get("companyName"))
        if position or company:
            break
    return ProfileEnrichment(
        linkedin_url=_first_text(profile.get("linkedinUrl")) or requested_url,
        full_name=" ".join(names) or None,
        position=position or _first_text(profile.get("headline")),
        company=company,
        location=_profile_location(profile.get("location")),
        email=_email_from_profile(profile.get("emails")),
        telegram=next((t for site in websites if (t := extract_telegram(site)) is not None), None),
        website=websites[0] if websites else None,
    )


async def enrich_profile(url: str, harvest: HarvestClient) -> ProfileEnrichment:
    # HarvestAPI quirks verified live: the documented profile parameter is `query`
    # (an undocumented `url` alias succeeds but findEmail is silently ignored), and
    # `main=true` also suppresses the email search. Only `query` + `findEmail=true`
    # returns the profile with emails.
    payload = await harvest.get_json(
        "/linkedin/profile",
        params={"query": url, "findEmail": "true"},
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("element"), dict):
        raise HarvestAPIError(502, "HarvestAPI returned an unexpected profile response.")
    return _profile_enrichment(payload["element"], url)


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


async def _cache_get(redis: Redis, key: str) -> Any | None:
    try:
        raw = await redis.get(key)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("redis_cache_read_failed", error_type=type(exc).__name__)
        return None
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(raw)
    except ValueError:
        logger.warning("redis_cache_entry_invalid")
        return None


async def _cache_set(redis: Redis, key: str, value: Any, ttl: int) -> None:
    try:
        await redis.set(key, json.dumps(value, ensure_ascii=False), ex=ttl)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("redis_cache_write_failed", error_type=type(exc).__name__)


@dataclass
class EnrichOutcome:
    enrichment: ProfileEnrichment | None
    error: str | None = None
    error_status: int = 502
    from_cache: bool = False


async def resolve_enrichments(
    urls: list[str],
    *,
    redis: Redis,
    harvest: HarvestClient,
    ttl: int,
    force_refresh: bool = False,
    fetch_missing: bool = True,
) -> dict[str, EnrichOutcome]:
    """Layer 3: prof_enrich:{url}. Paid calls only for profiles missing from the cache.

    Failed profiles are reported per URL and never cached. With fetch_missing=False only
    already-cached results are returned (free).
    """
    unique: dict[str, str] = {}
    for url in urls:
        unique.setdefault(normalize_profile_url(url), url)

    outcomes: dict[str, EnrichOutcome] = {}
    to_fetch: list[tuple[str, str]] = []
    for norm, url in unique.items():
        if not force_refresh:
            raw = await _cache_get(redis, f"prof_enrich:{norm}")
            if raw is not None:
                try:
                    outcomes[norm] = EnrichOutcome(ProfileEnrichment.model_validate(raw), from_cache=True)
                    continue
                except ValidationError:
                    logger.warning("redis_cache_entry_invalid")
        if fetch_missing:
            to_fetch.append((norm, url))

    if to_fetch:
        results = await asyncio.gather(
            *(enrich_profile(url, harvest) for _, url in to_fetch),
            return_exceptions=True,
        )
        for (norm, _), result in zip(to_fetch, results):
            if isinstance(result, HarvestAPIError):
                outcomes[norm] = EnrichOutcome(None, error=result.detail, error_status=result.http_status)
            elif isinstance(result, BaseException):
                logger.warning("profile_enrichment_failed", error_type=type(result).__name__)
                outcomes[norm] = EnrichOutcome(None, error="Profile enrichment failed.")
            else:
                outcomes[norm] = EnrichOutcome(result)
                await _cache_set(redis, f"prof_enrich:{norm}", result.model_dump(mode="json"), ttl)
    return outcomes


def _apply_enrichment(employee: Employee, enrichment: ProfileEnrichment) -> Employee:
    contacts = employee.contacts.model_copy(
        update={
            "email": enrichment.email or employee.contacts.email,
            "telegram": enrichment.telegram or employee.contacts.telegram,
            "website": enrichment.website or employee.contacts.website,
        }
    )
    return employee.model_copy(update={"contacts": contacts})


async def _fetch_leads(
    *,
    company: str,
    company_linkedin_url: str | None,
    query_names: list[str],
    found_company: str | None,
    limit: int,
    harvest: HarvestClient,
    settings: Settings,
) -> tuple[list[Employee], bool]:
    """Paid lead-search. Returns (current leaders, exhausted)."""
    employees: list[Employee] = []
    seen_profiles: set[str] = set()
    session_id = str(uuid.uuid4())
    exhausted = False
    for page in range(1, settings.lead_max_pages + 1):
        payload = await harvest.get_json(
            "/linkedin/lead-search",
            params={
                "currentCompanies": company_linkedin_url or company,
                # 130 Strategic, 210 Experienced Manager, 220 Director, 300 VP, 310 CXO, 320 Owner/Partner
                "seniorityLevelIds": LEADERSHIP_SENIORITY_IDS,
                "page": str(page),
                "sessionId": session_id,
            },
        )
        items = _lead_items(payload)
        for item in items:
            employee = _employee_from_lead(item, query_names, found_company, company_linkedin_url)
            if employee is None:
                continue
            if settings.rf_cis_only and not is_rf_cis_location(employee.location):
                continue
            profile_key = normalize_profile_url(employee.linkedin_url)
            if profile_key in seen_profiles:
                continue
            seen_profiles.add(profile_key)
            employees.append(employee)
            if len(employees) >= limit:
                break
        if len(employees) >= limit:
            break
        if not items or not _has_next_page(payload, page):
            exhausted = True
            break
    return employees, exhausted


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
    """Three independent cache layers: comp:* -> leads:* -> prof_enrich:*.

    A later call (e.g. find_email=true after find_email=false) re-uses the paid
    company-search and lead-search results and pays only for missing profiles.
    """
    normalized_company = company.strip()
    ttl = settings.cache_ttl_seconds
    variants = company_variants(normalized_company)
    paid_calls = False

    # Layer 1: company-search
    comp_key = f"comp:{normalized_company.casefold()}"
    comp = None if force_refresh else await _cache_get(redis, comp_key)
    if not (isinstance(comp, dict) and isinstance(comp.get("found_company"), str)):
        found_name, found_url = await _company_match(normalized_company, variants, harvest)
        paid_calls = True
        comp = {"found_company": found_name, "company_linkedin_url": found_url, "variants": variants}
        await _cache_set(redis, comp_key, comp, ttl)
    found_company: str = comp["found_company"]
    company_linkedin_url: str | None = comp.get("company_linkedin_url")

    # Layer 2: lead-search (filtered current leaders, before the limit cut)
    leads_key = f"leads:{company_cache_slug(company_linkedin_url, normalized_company)}"
    if settings.rf_cis_only:
        leads_key += ":rf_cis"  # the cached list is already location-filtered
    leads: list[Employee] | None = None
    exhausted = False
    cached_leads = None if force_refresh else await _cache_get(redis, leads_key)
    if isinstance(cached_leads, dict) and isinstance(cached_leads.get("employees"), list):
        try:
            candidate = [Employee.model_validate(e) for e in cached_leads["employees"]]
            exhausted = bool(cached_leads.get("exhausted"))
            if len(candidate) >= limit or exhausted:
                leads = candidate
        except ValidationError:
            logger.warning("redis_cache_entry_invalid")
    if leads is None:
        matched_names = list(dict.fromkeys([*variants, found_company]))
        leads, exhausted = await _fetch_leads(
            company=normalized_company,
            company_linkedin_url=company_linkedin_url,
            query_names=matched_names,
            found_company=found_company,
            limit=limit,
            harvest=harvest,
            settings=settings,
        )
        paid_calls = True
        await _cache_set(
            redis,
            leads_key,
            {"employees": [e.model_dump(mode="json") for e in leads], "exhausted": exhausted},
            ttl,
        )

    employees = leads[:limit]

    # Layer 3: prof_enrich:* (free overlay of cached profiles; paid calls only if find_email)
    if employees:
        outcomes = await resolve_enrichments(
            [e.linkedin_url for e in employees],
            redis=redis,
            harvest=harvest,
            ttl=ttl,
            force_refresh=force_refresh and find_email,
            fetch_missing=find_email,
        )
        attempted = [o for o in outcomes.values() if not o.from_cache]
        if attempted:
            paid_calls = True
        if attempted and len(attempted) == len(outcomes) and all(o.error for o in attempted):
            raise HarvestAPIError(attempted[0].error_status, attempted[0].error or "HarvestAPI profile enrichment failed.")
        if any(o.error for o in attempted):
            logger.warning("profile_enrichment_partial", failed=sum(1 for o in attempted if o.error), total=len(outcomes))
        merged: list[Employee] = []
        for employee in employees:
            outcome = outcomes.get(normalize_profile_url(employee.linkedin_url))
            merged.append(
                _apply_enrichment(employee, outcome.enrichment) if outcome and outcome.enrichment else employee
            )
        employees = merged

    response = EmployeesResponse(
        company_query=normalized_company,
        company_found=found_company,
        cached=not paid_calls,
        total_found=len(employees),
        employees=employees,
    )
    logger.info("employee_search_completed", total_found=response.total_found, find_email=find_email, cached=response.cached)
    return response
