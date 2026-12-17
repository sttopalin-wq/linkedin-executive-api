import asyncio
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
import structlog

from app.config import Settings

logger = structlog.get_logger(__name__)


class HarvestAPIError(Exception):
    def __init__(self, http_status: int, detail: str, upstream_status: int | None = None) -> None:
        super().__init__(detail)
        self.http_status = http_status
        self.detail = detail
        self.upstream_status = upstream_status


class HarvestClient:
    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self._semaphore = asyncio.Semaphore(settings.harvest_max_concurrency)

    async def get_json(self, path: str, params: dict[str, str]) -> Any:
        headers = {"X-API-Key": self._settings.harvest_api_key.get_secret_value()}
        max_attempts = self._settings.harvest_max_retries + 1

        for attempt in range(max_attempts):
            response: httpx.Response | None = None
            try:
                async with self._semaphore:
                    response = await self._client.get(path, params=params, headers=headers)
            except httpx.RequestError as exc:
                if attempt + 1 >= max_attempts:
                    logger.warning(
                        "harvest_request_failed",
                        endpoint=path,
                        attempts=max_attempts,
                        error_type=type(exc).__name__,
                    )
                    raise HarvestAPIError(
                        502,
                        "HarvestAPI could not be reached after retries.",
                    ) from exc
                await asyncio.sleep(self._retry_delay(attempt, None))
                continue

            if response.status_code == 402:
                raise HarvestAPIError(
                    402,
                    "HarvestAPI rejected the request because of billing or plan limits.",
                    upstream_status=402,
                )

            if response.status_code == 429 or response.status_code >= 500:
                if attempt + 1 < max_attempts:
                    delay = self._retry_delay(attempt, response.headers.get("Retry-After"))
                    logger.warning(
                        "harvest_retrying",
                        endpoint=path,
                        upstream_status=response.status_code,
                        attempt=attempt + 1,
                        retry_delay_seconds=round(delay, 2),
                    )
                    await asyncio.sleep(delay)
                    continue
                if response.status_code == 429:
                    raise HarvestAPIError(
                        429,
                        "HarvestAPI rate limit remained after retries.",
                        upstream_status=429,
                    )
                raise HarvestAPIError(
                    502,
                    "HarvestAPI returned a server error after retries.",
                    upstream_status=response.status_code,
                )

            if response.is_error:
                logger.warning(
                    "harvest_rejected_request",
                    endpoint=path,
                    upstream_status=response.status_code,
                )
                raise HarvestAPIError(
                    502,
                    f"HarvestAPI rejected the upstream request (HTTP {response.status_code}).",
                    upstream_status=response.status_code,
                )

            try:
                return response.json()
            except ValueError as exc:
                raise HarvestAPIError(
                    502,
                    "HarvestAPI returned a response that is not valid JSON.",
                    upstream_status=response.status_code,
                ) from exc

        raise HarvestAPIError(502, "HarvestAPI request failed unexpectedly.")

    def _retry_delay(self, attempt: int, retry_after: str | None) -> float:
        delay: float | None = None
        if retry_after:
            try:
                delay = max(0.0, float(retry_after))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
                except (TypeError, ValueError, OverflowError):
                    delay = None
        if delay is None:
            delay = self._settings.retry_base_delay_seconds * (2**attempt)
            delay += random.uniform(0.0, min(0.25, delay / 4))
        return min(delay, self._settings.retry_max_delay_seconds)
