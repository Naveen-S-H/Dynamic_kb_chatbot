from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from jwt import PyJWTError

from app.config import Settings


class InvalidTokenError(Exception):
    """Raised when an access token is missing, malformed, expired, or invalid."""


def create_access_token(user_id: str, role: str, settings: Settings) -> str:
    """Create a signed JWT access token for a user ID and role."""
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=settings.jwt_expire_minutes)
    payload = {
        "sub": user_id,
        "role": role,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    return jwt.encode(
        payload,
        settings.auth_secret_key,
        algorithm=settings.jwt_algorithm,
    )


def decode_access_token(token: str, settings: Settings) -> dict[str, Any]:
    """Verify and decode a JWT access token, raising InvalidTokenError on failure."""
    if not token:
        raise InvalidTokenError("Missing access token.")

    try:
        payload = jwt.decode(
            token,
            settings.auth_secret_key,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "role", "exp"]},
        )
    except PyJWTError as exc:
        raise InvalidTokenError("Invalid or expired access token.") from exc

    sub = payload.get("sub")
    role = payload.get("role")
    if not isinstance(sub, str) or not sub or not isinstance(role, str) or not role:
        raise InvalidTokenError("Token is missing required subject or role claims.")

    return payload
