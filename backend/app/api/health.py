import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from qdrant_client import AsyncQdrantClient

from app.deps import get_db, get_qdrant

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


async def _probe_dependency(name: str, check_fn: Callable[[], Awaitable[Any]]) -> dict[str, Any]:
    """Run an async dependency check and measure latency in milliseconds."""
    start = time.perf_counter()
    try:
        await check_fn()
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        return {"status": "ok", "latency_ms": elapsed_ms}
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        logger.warning("Health check failed for %s: %s", name, exc)
        return {
            "status": "error",
            "latency_ms": elapsed_ms,
            "detail": str(exc) or exc.__class__.__name__,
        }


@router.get("/health")
async def health_check(
    db: AsyncIOMotorDatabase = Depends(get_db),
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
) -> JSONResponse:
    """Verify live connectivity to MongoDB and Qdrant."""
    mongo_result, qdrant_result = await asyncio.gather(
        _probe_dependency("mongodb", lambda: db.command("ping")),
        _probe_dependency("qdrant", lambda: qdrant.get_collections()),
    )

    checks = {
        "mongodb": mongo_result,
        "qdrant": qdrant_result,
    }
    is_healthy = all(item["status"] == "ok" for item in checks.values())

    return JSONResponse(
        status_code=status.HTTP_200_OK if is_healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ok" if is_healthy else "degraded",
            "checks": checks,
        },
    )
