import asyncio
import csv
import io
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

import httpx
import structlog
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError
from structlog.contextvars import bind_contextvars, clear_contextvars

from app.config import Settings, get_settings
from app.directory import normalize_profile_url, resolve_enrichments, search_employees
from app.jobs import load_job, run_job, save_job
from app.harvest import HarvestAPIError, HarvestClient
from app.schemas import (
    Contacts,
    EmployeesResponse,
    EnrichedEmployee,
    EnrichRequest,
    EnrichResponse,
    JobCreateResponse,
    JobStatusResponse,
)
from app.ratelimit import SlidingWindowLimiter, enforce_rate_limit
from app.security import require_api_key

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.JSONRenderer(),
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )


_CSV_COLUMNS = ["full_name", "position", "linkedin_url", "location", "email", "phone", "telegram", "website"]


def _csv_safe(value: str | None) -> str:
    # Neutralise spreadsheet formula injection from third-party data.
    text = value or ""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def employees_to_csv(result: EmployeesResponse) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_CSV_COLUMNS)
    for e in result.employees:
        c = e.contacts
        writer.writerow(
            [_csv_safe(v) for v in (e.full_name, e.position, e.linkedin_url, e.location,
                                    c.email, c.phone, c.telegram, c.website)]
        )
    return "\ufeff" + buffer.getvalue()


def _clean_company(company: str) -> str:
    cleaned = company.strip()
    if len(cleaned) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="company must contain at least 2 non-whitespace characters.",
        )
    return cleaned


def _csv_response(result: EmployeesResponse) -> Response:
    return Response(
        content=employees_to_csv(result),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="employees.csv"'},
    )


def create_app(settings_override: Settings | None = None) -> FastAPI:
    _configure_logging()
    settings = settings_override or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        redis_client: Redis = Redis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=settings.redis_socket_timeout_seconds,
            socket_timeout=settings.redis_socket_timeout_seconds,
            health_check_interval=30,
        )
        timeout = httpx.Timeout(
            connect=settings.connect_timeout_seconds,
            read=settings.read_timeout_seconds,
            write=settings.write_timeout_seconds,
            pool=settings.pool_timeout_seconds,
        )
        limits = httpx.Limits(
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=30.0,
        )
        http_client = httpx.AsyncClient(
            base_url=settings.harvest_base_url.rstrip("/"),
            timeout=timeout,
            limits=limits,
            follow_redirects=False,
            headers={"Accept": "application/json"},
        )
        app.state.redis = redis_client
        app.state.harvest = HarvestClient(http_client, settings)
        app.state.job_tasks = set()
        try:
            yield
        finally:
            for task in list(app.state.job_tasks):
                task.cancel()
            await http_client.aclose()
            await redis_client.aclose()

    app = FastAPI(
        title="LinkedIn Executive Directory API",
        version="1.0.0",
        description="Search current company leaders through the configured HarvestAPI account.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.limiter = SlidingWindowLimiter()

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID", "")
        if not _REQUEST_ID_RE.fullmatch(request_id):
            request_id = str(uuid.uuid4())
        bind_contextvars(request_id=request_id)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            clear_contextvars()

    @app.exception_handler(HarvestAPIError)
    async def harvest_error_handler(_: Request, exc: HarvestAPIError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"detail": exc.detail},
        )

    @app.get("/health", tags=["health"])
    async def health(request: Request) -> JSONResponse:
        redis_client: Redis = request.app.state.redis
        try:
            await redis_client.ping()
        except (RedisError, OSError, TimeoutError):
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"status": "unhealthy", "redis": "unavailable"},
            )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={"status": "ok", "redis": "ok"},
        )

    @app.get(
        "/api/v1/employees",
        response_model=EmployeesResponse,
        responses={200: {"content": {"text/csv": {}}}},
        tags=["employees"],
        dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
    )
    async def get_employees(
        request: Request,
        company: Annotated[str, Query(min_length=2, max_length=150)],
        limit: Annotated[int, Query(ge=1, le=50)] = settings.default_limit,
        find_email: bool = False,
        force_refresh: bool = False,
        format: Literal["json", "csv"] = "json",
    ):
        normalized_company = _clean_company(company)
        result = await search_employees(
            company=normalized_company,
            limit=limit,
            find_email=find_email,
            force_refresh=force_refresh,
            redis=request.app.state.redis,
            harvest=request.app.state.harvest,
            settings=request.app.state.settings,
        )
        if format == "csv":
            return _csv_response(result)
        return result

    @app.post(
        "/api/v1/employees/enrich",
        response_model=EnrichResponse,
        tags=["employees"],
        dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
    )
    async def enrich_employees(request: Request, body: EnrichRequest) -> EnrichResponse:
        """Pay for enrichment only of the given profiles; cached profiles are free."""
        urls = [str(u) for u in body.linkedin_urls]
        outcomes = await resolve_enrichments(
            urls,
            redis=request.app.state.redis,
            harvest=request.app.state.harvest,
            ttl=settings.cache_ttl_seconds,
            force_refresh=body.force_refresh,
        )
        items: list[EnrichedEmployee] = []
        seen: set[str] = set()
        for url in urls:
            norm = normalize_profile_url(url)
            if norm in seen:
                continue
            seen.add(norm)
            outcome = outcomes[norm]
            enr = outcome.enrichment
            if enr is None:
                items.append(
                    EnrichedEmployee(
                        full_name=None, position=None, company=None, is_current=None,
                        linkedin_url=url, location=None,
                        contacts=Contacts(email=None, phone=None, telegram=None, website=None),
                        from_cache=False, error=outcome.error,
                    )
                )
                continue
            items.append(
                EnrichedEmployee(
                    full_name=enr.full_name, position=enr.position, company=enr.company,
                    is_current=True if enr.position else None,
                    linkedin_url=enr.linkedin_url, location=enr.location,
                    contacts=Contacts(email=enr.email, phone=None, telegram=enr.telegram, website=enr.website),
                    from_cache=outcome.from_cache, error=None,
                )
            )
        ok = [i for i in items if i.error is None]
        return EnrichResponse(
            enriched_count=len(ok),
            from_cache_count=sum(1 for i in ok if i.from_cache),
            failed_count=len(items) - len(ok),
            employees=items,
        )

    @app.post(
        "/api/v1/jobs",
        status_code=status.HTTP_202_ACCEPTED,
        tags=["jobs"],
        dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
        response_model=JobCreateResponse,
    )
    async def create_job(
        request: Request,
        company: Annotated[str, Query(min_length=2, max_length=150)],
        limit: Annotated[int, Query(ge=1, le=50)] = settings.default_limit,
        find_email: bool = False,
        force_refresh: bool = False,
    ) -> JSONResponse:
        """Start a search in the background; poll GET /api/v1/jobs/{job_id} for the result."""
        normalized_company = _clean_company(company)
        job_id = str(uuid.uuid4())
        try:
            await save_job(
                request.app.state.redis,
                job_id,
                {"job_id": job_id, "status": "queued", "result": None, "error": None},
                settings.job_ttl_seconds,
            )
        except (RedisError, OSError, TimeoutError):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Job storage (Redis) is unavailable.",
            )
        task = asyncio.create_task(
            run_job(
                job_id,
                company=normalized_company,
                limit=limit,
                find_email=find_email,
                force_refresh=force_refresh,
                redis=request.app.state.redis,
                harvest=request.app.state.harvest,
                settings=settings,
            )
        )
        request.app.state.job_tasks.add(task)
        task.add_done_callback(request.app.state.job_tasks.discard)
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"job_id": job_id, "status": "queued", "status_url": f"/api/v1/jobs/{job_id}"},
        )

    @app.get(
        "/api/v1/jobs/{job_id}",
        tags=["jobs"],
        dependencies=[Depends(require_api_key), Depends(enforce_rate_limit)],
        response_model=JobStatusResponse,
    )
    async def get_job(
        request: Request,
        job_id: uuid.UUID,
        format: Literal["json", "csv"] = "json",
    ):
        try:
            record = await load_job(request.app.state.redis, str(job_id))
        except (RedisError, OSError, TimeoutError):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Job storage (Redis) is unavailable.",
            )
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found or expired.")
        if format == "csv":
            if record.get("status") != "done":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Job is {record.get('status')}; CSV is available only when it is done.",
                )
            return _csv_response(EmployeesResponse.model_validate(record["result"]))
        return record

    return app


app = create_app()
