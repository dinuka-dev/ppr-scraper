"""Authentication dependencies for protected scraper operations."""

from hmac import compare_digest
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

_bearer = HTTPBearer(auto_error=False)


async def require_scraper_api_token(
    request: Request,
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(_bearer),
    ],
) -> None:
    """Require the configured inbound token before protected route work."""
    expected_token = (
        request.app.state.dependencies.settings.scraper_api_token.get_secret_value()
    )
    supplied_token = credentials.credentials if credentials is not None else ""

    if credentials is None or not compare_digest(supplied_token, expected_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
