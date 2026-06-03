"""Self-signed JWT helpers used for issuing and validating bearer tokens."""

from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from app.core.config import settings


def create_access_token(subject: str, claims: dict[str, Any] | None = None) -> str:
    """Create a signed JWT for ``subject`` with the standard registered claims.

    ``subject`` becomes the ``sub`` claim (typically the user id). Any extra
    application claims (e.g. ``name``, ``type``) can be passed via ``claims``.
    """
    now = datetime.now(UTC)
    payload: dict[str, Any] = {
        "sub": subject,
        "iat": now,
        "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
        "iss": settings.JWT_ISSUER,
    }
    if claims:
        payload.update(claims)

    return jwt.encode(
        payload,
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )


def decode_access_token(token: str) -> dict[str, Any]:
    """Decode and validate a JWT, returning its claims.

    Raises :class:`jwt.InvalidTokenError` (or a subclass) when the token is
    missing required claims, expired, has a bad signature, or a wrong issuer.
    """
    return jwt.decode(
        token,
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithms=[settings.JWT_ALGORITHM],
        issuer=settings.JWT_ISSUER,
        options={"require": ["exp", "iat", "sub"]},
    )
