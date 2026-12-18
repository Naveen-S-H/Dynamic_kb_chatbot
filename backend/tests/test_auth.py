from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from bson import ObjectId
from httpx import ASGITransport, AsyncClient
import jwt
import pytest
from pymongo.errors import DuplicateKeyError

from app.config import Settings
from app.core.security.passwords import hash_password
from app.deps import get_db
from app.main import create_app


class FakeUsersCollection:
    """In-memory async fake of Motor's users collection with unique email enforcement."""

    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    async def insert_one(self, document: dict[str, Any]) -> SimpleNamespace:
        email = document["email"]
        if any(existing["email"] == email for existing in self.docs):
            raise DuplicateKeyError(f"E11000 duplicate key error on email: {email}")

        stored = dict(document)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self.docs:
            if all(doc.get(key) == value for key, value in query.items()):
                return dict(doc)
        return None


class FakeDatabase:
    """Minimal in-memory fake MongoDB database supporting db['users']."""

    def __init__(self) -> None:
        self._collections: dict[str, FakeUsersCollection] = {
            "users": FakeUsersCollection(),
        }

    def __getitem__(self, name: str) -> FakeUsersCollection:
        return self._collections[name]


def _make_auth_settings(*, rate_limit_max: int = 10) -> Settings:
    return Settings(
        _env_file=None,
        app_name="Test Auth API",
        mongo_url="mongodb://localhost:27017",
        mongo_db_name="test_db",
        qdrant_url="http://localhost:6335",
        qdrant_api_key="test-key",
        qdrant_collection="test_collection",
        google_api_key="test-google-key",
        auth_secret_key="super-secret-unit-test-key-32bytes",
        jwt_algorithm="HS256",
        jwt_expire_minutes=60,
        cookie_name="access_token",
        cookie_secure=False,
        cookie_samesite="lax",
        auth_rate_limit_max=rate_limit_max,
        auth_rate_limit_window_sec=60,
    )


def _build_auth_app(
    fake_db: object | None = None,
    *,
    rate_limit_max: int = 10,
) -> tuple[Any, Settings, object]:
    settings = _make_auth_settings(rate_limit_max=rate_limit_max)
    db = fake_db if fake_db is not None else FakeDatabase()
    app = create_app(settings=settings)
    app.dependency_overrides[get_db] = lambda: db
    return app, settings, db


@pytest.mark.asyncio
async def test_register_creates_user_sets_httponly_cookie_and_rejects_duplicate() -> None:
    app, settings, _ = _build_auth_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/auth/register",
            json={
                "email": "Alice@Example.com",
                "name": "Alice",
                "password": "strong-password-123",
            },
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["email"] == "alice@example.com"
        assert body["name"] == "Alice"
        assert body["role"] == "user"
        assert body["is_active"] is True
        assert "password_hash" not in body

        set_cookie = resp.headers.get("set-cookie", "")
        assert f"{settings.cookie_name}=" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=lax" in set_cookie

        dup_resp = await client.post(
            "/auth/register",
            json={
                "email": "alice@example.com",
                "name": "Alice Clone",
                "password": "another-password-123",
            },
        )
        assert dup_resp.status_code == 409


@pytest.mark.asyncio
async def test_login_sets_cookie_and_rejects_bad_credentials_uniformly() -> None:
    app, settings, _ = _build_auth_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(
            "/auth/register",
            json={
                "email": "bob@example.com",
                "name": "Bob",
                "password": "correct-horse-battery",
            },
        )
        client.cookies.clear()

        bad_pass = await client.post(
            "/auth/login",
            json={"email": "bob@example.com", "password": "wrong-password"},
        )
        unknown_email = await client.post(
            "/auth/login",
            json={"email": "nobody@example.com", "password": "wrong-password"},
        )
        assert bad_pass.status_code == 401
        assert unknown_email.status_code == 401
        assert bad_pass.json()["detail"] == unknown_email.json()["detail"] == "Invalid credentials."

        ok_resp = await client.post(
            "/auth/login",
            json={"email": "bob@example.com", "password": "correct-horse-battery"},
        )
        assert ok_resp.status_code == 200
        assert "password_hash" not in ok_resp.json()
        set_cookie = ok_resp.headers.get("set-cookie", "")
        assert f"{settings.cookie_name}=" in set_cookie
        assert "HttpOnly" in set_cookie


@pytest.mark.asyncio
async def test_me_requires_valid_cookie_and_rejects_tampered_or_expired_tokens() -> None:
    app, settings, _ = _build_auth_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        missing = await client.get("/auth/me")
        assert missing.status_code == 401

        client.cookies.set(settings.cookie_name, "not.a.valid.jwt")
        tampered = await client.get("/auth/me")
        assert tampered.status_code == 401

        expired_token = jwt.encode(
            {
                "sub": str(ObjectId()),
                "role": "user",
                "exp": int((datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp()),
            },
            settings.auth_secret_key,
            algorithm=settings.jwt_algorithm,
        )
        client.cookies.set(settings.cookie_name, expired_token)
        expired = await client.get("/auth/me")
        assert expired.status_code == 401
        client.cookies.clear()

        reg = await client.post(
            "/auth/register",
            json={
                "email": "carol@example.com",
                "name": "Carol",
                "password": "secret-password-123",
            },
        )
        assert reg.status_code == 201

        me_resp = await client.get("/auth/me")
        assert me_resp.status_code == 200
        me_body = me_resp.json()
        assert me_body["email"] == "carol@example.com"
        assert "password_hash" not in me_body


@pytest.mark.asyncio
async def test_admin_ping_enforces_rbac_for_user_vs_admin() -> None:
    fake_db = FakeDatabase()
    admin_id = ObjectId()
    await fake_db["users"].insert_one(
        {
            "_id": admin_id,
            "email": "admin@example.com",
            "name": "Admin",
            "password_hash": hash_password("admin-password-123"),
            "role": "admin",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )

    app, _, _ = _build_auth_app(fake_db=fake_db)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Standard user gets 403 Forbidden
        await client.post(
            "/auth/register",
            json={
                "email": "regular@example.com",
                "name": "Regular",
                "password": "user-password-123",
            },
        )
        user_ping = await client.get("/admin/ping")
        assert user_ping.status_code == 403

        # Admin gets 200 OK
        client.cookies.clear()
        login_admin = await client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "admin-password-123"},
        )
        assert login_admin.status_code == 200

        admin_ping = await client.get("/admin/ping")
        assert admin_ping.status_code == 200
        assert admin_ping.json() == {
            "status": "ok",
            "admin_id": str(admin_id),
            "role": "admin",
        }


@pytest.mark.asyncio
async def test_login_rate_limiter_returns_429_with_retry_after() -> None:
    app, _, _ = _build_auth_app(rate_limit_max=3)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for _ in range(3):
            resp = await client.post(
                "/auth/login",
                json={"email": "missing@example.com", "password": "bad"},
            )
            assert resp.status_code == 401

        blocked = await client.post(
            "/auth/login",
            json={"email": "missing@example.com", "password": "bad"},
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_logout_clears_session_cookie() -> None:
    app, settings, _ = _build_auth_app()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(
            "/auth/register",
            json={
                "email": "dave@example.com",
                "name": "Dave",
                "password": "dave-password-123",
            },
        )
        assert (await client.get("/auth/me")).status_code == 200

        logout_resp = await client.post("/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json() == {"status": "ok"}

        set_cookie = logout_resp.headers.get("set-cookie", "")
        assert f"{settings.cookie_name}=" in set_cookie
        assert "Max-Age=0" in set_cookie

        after_logout = await client.get("/auth/me")
        assert after_logout.status_code == 401


@pytest.mark.asyncio
async def test_get_current_user_does_not_swallow_db_errors_into_401() -> None:
    failing_users = SimpleNamespace(find_one=AsyncMock(side_effect=RuntimeError("db down")))
    failing_db = {"users": failing_users}
    app, settings, _ = _build_auth_app(fake_db=failing_db)

    valid_token = jwt.encode(
        {
            "sub": str(ObjectId()),
            "role": "user",
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp()),
        },
        settings.auth_secret_key,
        algorithm=settings.jwt_algorithm,
    )

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
        cookies={settings.cookie_name: valid_token},
    ) as client:
        resp = await client.get("/auth/me")
        assert resp.status_code == 500
