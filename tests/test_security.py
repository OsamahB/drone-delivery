from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import settings
from app.core.security import create_access_token, decode_access_token


def test_roundtrip_preserves_subject_and_claims() -> None:
    token = create_access_token("user-123", claims={"name": "alice", "type": "ADMIN"})

    payload = decode_access_token(token)

    assert payload["sub"] == "user-123"
    assert payload["name"] == "alice"
    assert payload["type"] == "ADMIN"
    assert payload["iss"] == settings.JWT_ISSUER
    assert {"iat", "exp"} <= payload.keys()


def test_tampered_signature_is_rejected() -> None:
    token = create_access_token("user-123")

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(
            token,
            "the-wrong-secret-that-is-also-32-bytes-long",
            algorithms=[settings.JWT_ALGORITHM],
            issuer=settings.JWT_ISSUER,
        )


def test_expired_token_is_rejected() -> None:
    expired = jwt.encode(
        {
            "sub": "user-123",
            "iat": datetime.now(UTC) - timedelta(hours=2),
            "exp": datetime.now(UTC) - timedelta(hours=1),
            "iss": settings.JWT_ISSUER,
        },
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )

    with pytest.raises(jwt.ExpiredSignatureError):
        decode_access_token(expired)


def test_wrong_issuer_is_rejected() -> None:
    token = jwt.encode(
        {
            "sub": "user-123",
            "iat": datetime.now(UTC),
            "exp": datetime.now(UTC) + timedelta(hours=1),
            "iss": "someone-else",
        },
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )

    with pytest.raises(jwt.InvalidIssuerError):
        decode_access_token(token)
