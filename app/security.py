import secrets

from fastapi import HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader


_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(
    request: Request,
    x_api_key: str | None = Security(_api_key_header),
) -> None:
    settings = request.app.state.settings
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid X-API-Key.",
        )
    expected = settings.service_api_key.get_secret_value().encode("utf-8")
    supplied = x_api_key.encode("utf-8")
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid X-API-Key.",
        )
