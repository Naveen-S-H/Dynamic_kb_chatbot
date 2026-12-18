from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from app.config import Settings
from app.deps import get_db, get_qdrant
from app.main import create_app


def _make_test_settings() -> Settings:
    return Settings(
        _env_file=None,
        app_name="Test Chatbot API",
        mongo_url="mongodb://localhost:27017",
        mongo_db_name="test_db",
        qdrant_url="http://localhost:6333",
        qdrant_api_key="test-key",
        qdrant_collection="test_collection",
        google_api_key="test-google-key",
        auth_secret_key="test-auth-secret",
    )


def _build_test_app(mock_db: object, mock_qdrant: object):
    app = create_app(settings=_make_test_settings())
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_qdrant] = lambda: mock_qdrant
    return app


@pytest.mark.asyncio
async def test_health_returns_200_when_both_databases_are_healthy() -> None:
    mock_db = SimpleNamespace(command=AsyncMock(return_value={"ok": 1.0}))
    mock_qdrant = SimpleNamespace(get_collections=AsyncMock(return_value=[]))
    app = _build_test_app(mock_db, mock_qdrant)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health", headers={"X-Request-ID": "req-healthy-123"})

    assert response.status_code == 200
    assert response.headers["x-request-id"] == "req-healthy-123"

    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["mongodb"]["status"] == "ok"
    assert isinstance(body["checks"]["mongodb"]["latency_ms"], float)
    assert body["checks"]["qdrant"]["status"] == "ok"
    assert isinstance(body["checks"]["qdrant"]["latency_ms"], float)


@pytest.mark.asyncio
async def test_health_generates_request_id_when_missing() -> None:
    mock_db = SimpleNamespace(command=AsyncMock(return_value={"ok": 1.0}))
    mock_qdrant = SimpleNamespace(get_collections=AsyncMock(return_value=[]))
    app = _build_test_app(mock_db, mock_qdrant)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert len(response.headers.get("x-request-id", "")) > 0


@pytest.mark.asyncio
async def test_health_returns_503_when_mongodb_fails() -> None:
    mock_db = SimpleNamespace(command=AsyncMock(side_effect=ConnectionError("mongo down")))
    mock_qdrant = SimpleNamespace(get_collections=AsyncMock(return_value=[]))
    app = _build_test_app(mock_db, mock_qdrant)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["mongodb"]["status"] == "error"
    assert "mongo down" in body["checks"]["mongodb"]["detail"]
    assert body["checks"]["qdrant"]["status"] == "ok"


@pytest.mark.asyncio
async def test_health_returns_503_when_qdrant_fails() -> None:
    mock_db = SimpleNamespace(command=AsyncMock(return_value={"ok": 1.0}))
    mock_qdrant = SimpleNamespace(
        get_collections=AsyncMock(side_effect=TimeoutError("qdrant timeout"))
    )
    app = _build_test_app(mock_db, mock_qdrant)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["mongodb"]["status"] == "ok"
    assert body["checks"]["qdrant"]["status"] == "error"
    assert "qdrant timeout" in body["checks"]["qdrant"]["detail"]


@pytest.mark.asyncio
async def test_health_returns_503_when_both_fail() -> None:
    mock_db = SimpleNamespace(command=AsyncMock(side_effect=RuntimeError("mongo unreachable")))
    mock_qdrant = SimpleNamespace(
        get_collections=AsyncMock(side_effect=RuntimeError("qdrant unreachable"))
    )
    app = _build_test_app(mock_db, mock_qdrant)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/health")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["checks"]["mongodb"]["status"] == "error"
    assert body["checks"]["qdrant"]["status"] == "error"
