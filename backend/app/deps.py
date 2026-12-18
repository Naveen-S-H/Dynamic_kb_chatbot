from typing import Any

from bson import ObjectId
from fastapi import Depends, HTTPException, Request, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from qdrant_client import AsyncQdrantClient

from app.config import Settings
from app.core.llm.base import LLMProvider
from app.core.llm.factory import get_embedding_provider, get_llm_provider
from app.core.security.jwt import InvalidTokenError, decode_access_token
from app.core.security.rate_limit import RateLimiter


def get_app_settings(request: Request) -> Settings:
    """Provide validated Settings attached to app.state."""
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("Application settings are not initialized on app.state.")
    return settings


def get_db(request: Request) -> AsyncIOMotorDatabase:
    """Provide the lifespan-managed MongoDB database handle from app.state."""
    db: AsyncIOMotorDatabase | None = getattr(request.app.state, "db", None)
    if db is None:
        raise RuntimeError("MongoDB database is not initialized on app.state.")
    return db


def get_qdrant(request: Request) -> AsyncQdrantClient:
    """Provide the lifespan-managed AsyncQdrantClient from app.state."""
    qdrant: AsyncQdrantClient | None = getattr(request.app.state, "qdrant", None)
    if qdrant is None:
        raise RuntimeError("Qdrant client is not initialized on app.state.")
    return qdrant


def get_embedder(settings: Settings = Depends(get_app_settings)) -> LLMProvider:
    """Provide the configured embedding provider (overridable in tests)."""
    return get_embedding_provider(settings)


def get_llm(settings: Settings = Depends(get_app_settings)) -> LLMProvider:
    """Provide the configured chat LLM provider (overridable in tests)."""
    return get_llm_provider(None, settings)


def get_rate_limiter(request: Request) -> RateLimiter:
    """Provide the app-scoped RateLimiter from app.state."""
    limiter: RateLimiter | None = getattr(request.app.state, "rate_limiter", None)
    if limiter is None:
        raise RuntimeError("Rate limiter is not initialized on app.state.")
    return limiter


async def _enforce_rate_limit(
    request: Request,
    limiter: RateLimiter,
    *,
    limit: int,
    window_sec: int,
    detail: str,
) -> None:
    """Shared sliding-window rate-limit guard keyed by route path + client IP."""
    client_ip = request.client.host if request.client else "unknown"
    key = f"{request.url.path}:{client_ip}"
    result = await limiter.check(key=key, limit=limit, window_sec=window_sec)
    if not result.allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail,
            headers={"Retry-After": str(result.retry_after)},
        )


async def enforce_auth_rate_limit(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> None:
    """Enforce per-IP + route sliding-window rate limiting on auth endpoints."""
    await _enforce_rate_limit(
        request,
        limiter,
        limit=settings.auth_rate_limit_max,
        window_sec=settings.auth_rate_limit_window_sec,
        detail="Too many authentication attempts. Please try again later.",
    )


async def enforce_chat_rate_limit(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> None:
    """Enforce per-IP + route sliding-window rate limiting on chat endpoints."""
    await _enforce_rate_limit(
        request,
        limiter,
        limit=settings.chat_rate_limit_max,
        window_sec=settings.chat_rate_limit_window_sec,
        detail="Too many chat requests. Please slow down.",
    )


def sanitize_user(user: dict[str, Any]) -> dict[str, Any]:
    """Return a safe public representation of a user document without password_hash."""
    return {
        "id": str(user["_id"]),
        "email": user["email"],
        "name": user["name"],
        "role": user["role"],
        "is_active": bool(user.get("is_active", False)),
        "created_at": user["created_at"],
    }


async def get_current_user(
    request: Request,
    settings: Settings = Depends(get_app_settings),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Authenticate request via HttpOnly JWT cookie and load active user from MongoDB."""
    token = request.cookies.get(settings.cookie_name)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
        )

    # Catch ONLY JWT errors here so database failures or 403s never masquerade as 401.
    try:
        payload = decode_access_token(token, settings)
    except InvalidTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session.",
        ) from exc

    user_id = payload["sub"]
    if not ObjectId.is_valid(user_id):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session.",
        )

    user = await db["users"].find_one({"_id": ObjectId(user_id)})
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session.",
        )

    if user.get("is_active") is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive.",
        )

    return sanitize_user(user)


def require_admin(
    current_user: dict[str, Any] = Depends(get_current_user),
) -> dict[str, Any]:
    """Authorize that the authenticated user holds the admin role."""
    if current_user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin privileges required.",
        )
    return current_user
