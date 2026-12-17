import time
from collections import deque

from fastapi import HTTPException, Request, status


class SlidingWindowLimiter:
    """In-process per-client limiter. Use a shared store if you run several replicas."""

    def __init__(self, window_seconds: float = 60.0, max_clients: int = 10_000) -> None:
        self._window = window_seconds
        self._max_clients = max_clients
        self._hits: dict[str, deque[float]] = {}

    def retry_after(self, key: str, limit: int, now: float | None = None) -> float | None:
        now = time.monotonic() if now is None else now
        if len(self._hits) > self._max_clients:
            self._hits.clear()
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= self._window:
            hits.popleft()
        if len(hits) >= limit:
            return max(0.0, self._window - (now - hits[0]))
        hits.append(now)
        return None


def enforce_rate_limit(request: Request) -> None:
    limit = request.app.state.settings.rate_limit_per_minute
    if limit <= 0:
        return
    client = request.client.host if request.client else "unknown"
    wait = request.app.state.limiter.retry_after(client, limit)
    if wait is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests.",
            headers={"Retry-After": str(int(wait) + 1)},
        )
