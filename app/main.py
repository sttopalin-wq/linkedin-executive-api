import csv
import io
import logging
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
from app.directory import search_employees
from app.harvest import HarvestAPIError, HarvestClient
from app.schemas import EmployeesResponse
from app.security import require_api_key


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
        try:
            yield
        finally:
            await http_client.aclose()
            await redis_client.aclose()

    app = FastAPI(
        title="LinkedIn Executive Directory API",
        version="1.0.0",
        description="Search current company leaders through the configured HarvestAPI account.",
        lifespan=lifespan,
    )
    app.state.settings = settings

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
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
        dependencies=[Depends(require_api_key)],
    )
    async def get_employees(
        request: Request,
        company: Annotated[str, Query(min_length=2, max_length=150)],
        limit: Annotated[int, Query(ge=1, le=50)] = 10,
        find_email: bool = False,
        force_refresh: bool = False,
        format: Literal["json", "csv"] = "json",
    ):
        normalized_company = company.strip()
        if len(normalized_company) < 2:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="company must contain at least 2 non-whitespace characters.",
            )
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
            return Response(
                content=employees_to_csv(result),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="employees.csv"'},
            )
        return result

    return app


app = create_app()
