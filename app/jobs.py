import json
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.config import Settings
from app.directory import search_employees
from app.harvest import HarvestAPIError, HarvestClient

logger = structlog.get_logger(__name__)


def job_key(job_id: str) -> str:
    return f"job:{job_id}"


async def save_job(redis: Redis, job_id: str, record: dict[str, Any], ttl: int) -> None:
    await redis.set(job_key(job_id), json.dumps(record, ensure_ascii=False), ex=ttl)


async def load_job(redis: Redis, job_id: str) -> dict[str, Any] | None:
    raw = await redis.get(job_key(job_id))
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return json.loads(raw)


async def run_job(
    job_id: str,
    *,
    company: str,
    limit: int,
    find_email: bool,
    force_refresh: bool,
    redis: Redis,
    harvest: HarvestClient,
    settings: Settings,
) -> None:
    ttl = settings.job_ttl_seconds
    record: dict[str, Any] = {"job_id": job_id, "status": "running", "result": None, "error": None}
    try:
        await save_job(redis, job_id, record, ttl)
        result = await search_employees(
            company=company,
            limit=limit,
            find_email=find_email,
            force_refresh=force_refresh,
            redis=redis,
            harvest=harvest,
            settings=settings,
        )
        record.update(status="done", result=result.model_dump(mode="json"))
    except HarvestAPIError as exc:
        record.update(status="failed", error=exc.detail, http_status=exc.http_status)
    except Exception as exc:  # noqa: BLE001 - a background task must never die silently
        logger.exception("job_failed", job_id=job_id, error_type=type(exc).__name__)
        record.update(status="failed", error="Internal error while processing the job.", http_status=500)
    try:
        await save_job(redis, job_id, record, ttl)
    except (RedisError, OSError, TimeoutError) as exc:
        logger.warning("job_save_failed", job_id=job_id, error_type=type(exc).__name__)
