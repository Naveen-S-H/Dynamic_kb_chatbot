import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
import os
import sys
from typing import Any
import uuid

# Guard against BLAS/OpenMP thread oversubscription and Windows event-loop quirks.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("OMP_NUM_THREADS", "1")
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi import FastAPI  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from qdrant_client import AsyncQdrantClient  # noqa: E402
from starlette.types import ASGIApp, Message, Receive, Scope, Send  # noqa: E402

from app.api.admin_analytics import router as admin_analytics_router  # noqa: E402
from app.api.admin_health import router as admin_health_router  # noqa: E402
from app.api.admin_sources import router as admin_sources_router  # noqa: E402
from app.api.admin_tools import router as admin_tools_router  # noqa: E402
from app.api.auth import router as auth_router  # noqa: E402
from app.api.chat import router as chat_router  # noqa: E402
from app.api.health import router as health_router  # noqa: E402
from app.config import Settings, get_settings  # noqa: E402
from app.core.ingestion.sync import scheduled_sync_loop  # noqa: E402
from app.core.logging import request_id_ctx, setup_logging  # noqa: E402
from app.core.security.rate_limit import InMemorySlidingWindowRateLimiter  # noqa: E402
from app.db.mongo import ensure_mongo_indexes  # noqa: E402
from app.db.qdrant import ensure_qdrant_collection  # noqa: E402

logger = logging.getLogger(__name__)


class RequestIDMiddleware:
    """Pure ASGI middleware that binds a request_id ContextVar and returns X-Request-ID."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming_id: str | None = None
        for header_name, header_value in scope.get("headers", []):
            if header_name.lower() == b"x-request-id":
                candidate = header_value.decode("latin-1").strip()
                if candidate:
                    incoming_id = candidate
                break

        request_id = incoming_id or uuid.uuid4().hex
        token = request_id_ctx.set(request_id)

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            request_id_ctx.reset(token)


async def _close_clients(
    mongo_client: AsyncIOMotorClient | None,
    qdrant_client: AsyncQdrantClient | None,
) -> None:
    """Close both database clients independently so one failure never skips the other."""
    if mongo_client is not None:
        try:
            mongo_client.close()
        except Exception:
            logger.exception("Error while closing MongoDB client")

    if qdrant_client is not None:
        try:
            await qdrant_client.close()
        except Exception:
            logger.exception("Error while closing Qdrant client")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Initialize logging and database clients on startup; close both on shutdown."""
    settings: Settings = getattr(app.state, "settings", None) or get_settings()
    app.state.settings = settings

    setup_logging(log_level=settings.log_level, log_dir=settings.log_dir)
    logger.info("Starting %s", settings.app_name)

    mongo_client: AsyncIOMotorClient | None = None
    qdrant_client: AsyncQdrantClient | None = None

    try:
        mongo_client = AsyncIOMotorClient(
            settings.mongo_url,
            serverSelectionTimeoutMS=5000,
        )
        db = mongo_client[settings.mongo_db_name]

        qdrant_client = AsyncQdrantClient(
            url=settings.qdrant_url,
            api_key=settings.qdrant_api_key,
            timeout=30.0,
        )

        await ensure_mongo_indexes(db)
        await ensure_qdrant_collection(qdrant_client, settings)

        app.state.mongo = mongo_client
        app.state.db = db
        app.state.qdrant = qdrant_client
        sync_task: asyncio.Task[None] | None = None
        if settings.sync_interval_minutes > 0:
            sync_task = asyncio.create_task(scheduled_sync_loop(app))
        app.state.sync_task = sync_task
        logger.info("Startup complete; databases ready")
    except Exception:
        await _close_clients(mongo_client, qdrant_client)
        raise

    try:
        yield
    finally:
        logger.info("Shutting down %s", settings.app_name)
        sync_task = getattr(app.state, "sync_task", None)
        if sync_task is not None and not sync_task.done():
            sync_task.cancel()
            try:
                await sync_task
            except asyncio.CancelledError:
                pass
        await _close_clients(mongo_client, qdrant_client)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    resolved_settings = settings or get_settings()

    application = FastAPI(
        title=resolved_settings.app_name,
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.rate_limiter = InMemorySlidingWindowRateLimiter()

    # RequestIDMiddleware wraps route execution; CORSMiddleware stays outermost for preflights.
    application.add_middleware(RequestIDMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.first_party_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    application.include_router(health_router)
    application.include_router(auth_router)
    application.include_router(admin_health_router)
    application.include_router(admin_analytics_router)
    application.include_router(admin_sources_router)
    application.include_router(admin_tools_router)
    application.include_router(chat_router)
    return application


def __getattr__(name: str) -> Any:
    """Lazily instantiate the ASGI app on attribute access (`uvicorn app.main:app`)."""
    if name == "app":
        return create_app()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
