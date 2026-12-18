from collections.abc import AsyncIterator
from datetime import datetime, timezone
import json
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from bson import ObjectId
from httpx import ASGITransport, AsyncClient, MockTransport, Response as HttpxResponse
import pytest
from pymongo.errors import DuplicateKeyError

from app.config import Settings
from app.core.chat.pipeline import stream_chat_reply
from app.core.ingestion.ssrf import SSRFError
from app.core.llm.base import ChatMessage, LLMResponse, LLMTransientError, StreamEvent, TokenUsage
from app.core.llm.fake import FakeLLMProvider
from app.core.retrieval.rewriter import rewrite_query
from app.core.retrieval.search import retrieve_context
from app.core.security.passwords import hash_password
from app.core.tools.registry import execute_webhook, extract_json_path, run_capture_lead
from app.deps import get_db, get_embedder, get_llm, get_qdrant
from app.main import create_app


class _InMemoryCollection:
    def __init__(self, *, unique_fields: tuple[str, ...] = ()) -> None:
        self.docs: list[dict[str, Any]] = []
        self._unique_fields = unique_fields

    async def insert_one(self, document: dict[str, Any]) -> SimpleNamespace:
        for field in self._unique_fields:
            if field in document and any(d.get(field) == document[field] for d in self.docs):
                raise DuplicateKeyError(f"Duplicate {field}")
        stored = dict(document)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return dict(doc)
        return None

    def find(self, query: dict[str, Any]) -> "_InMemoryCursor":
        matched = [dict(d) for d in self.docs if all(d.get(k) == v for k, v in query.items())]
        return _InMemoryCursor(matched)

    async def update_one(
        self,
        query: dict[str, Any],
        update: dict[str, Any],
        upsert: bool = False,
    ) -> SimpleNamespace:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                if "$set" in update:
                    doc.update(update["$set"])
                return SimpleNamespace(matched_count=1, modified_count=1)
        if upsert:
            created = dict(query)
            if "$set" in update:
                created.update(update["$set"])
            self.docs.append(created)
            return SimpleNamespace(matched_count=0, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    async def delete_one(self, query: dict[str, Any]) -> SimpleNamespace:
        for idx, doc in enumerate(self.docs):
            if all(doc.get(k) == v for k, v in query.items()):
                del self.docs[idx]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query: dict[str, Any]) -> SimpleNamespace:
        before = len(self.docs)
        self.docs = [d for d in self.docs if not all(d.get(k) == v for k, v in query.items())]
        return SimpleNamespace(deleted_count=before - len(self.docs))


class _InMemoryCursor:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def sort(self, field: str, direction: int) -> "_InMemoryCursor":
        self._items.sort(key=lambda d: d.get(field), reverse=(direction < 0))
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        if length is None:
            return list(self._items)
        return list(self._items[:length])


class FakeChatDB:
    def __init__(self) -> None:
        self._cols = {
            "users": _InMemoryCollection(unique_fields=("email",)),
            "settings": _InMemoryCollection(),
            "webhooks": _InMemoryCollection(unique_fields=("name",)),
            "leads": _InMemoryCollection(),
            "conversations": _InMemoryCollection(),
            "messages": _InMemoryCollection(),
            "usage_logs": _InMemoryCollection(),
        }

    def __getitem__(self, name: str) -> _InMemoryCollection:
        return self._cols[name]


class FakeQueryQdrant:
    def __init__(self, points: list[SimpleNamespace] | None = None) -> None:
        self._points = points or []

    async def query_points(
        self,
        collection_name: str,
        query: list[float],
        query_filter: Any = None,
        limit: int = 5,
        with_payload: bool = True,
    ) -> SimpleNamespace:
        return SimpleNamespace(points=self._points[:limit])


class ScriptedLLMProvider(FakeLLMProvider):
    """FakeLLMProvider with scripted generate() responses for deterministic agent loops."""

    def __init__(self, scripted_generates: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._scripted = list(scripted_generates or [])

    async def generate(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        self.calls += 1
        text = self._scripted.pop(0) if self._scripted else self.response_text
        usage = self._estimate_usage(system, messages, text)
        return LLMResponse(
            text=text,
            usage=usage,
            model=model or self.model_name,
            provider=self.provider_name,
            latency_ms=1,
        )


def _make_chat_settings() -> Settings:
    return Settings(
        _env_file=None,
        mongo_url="mongodb://localhost:27017",
        mongo_db_name="test_db",
        qdrant_url="http://localhost:6335",
        qdrant_api_key="test-key",
        qdrant_collection="test_collection",
        google_api_key="test-google-key",
        auth_secret_key="super-secret-unit-test-key-32bytes",
        embedding_dim=3072,
        rag_top_k=5,
        similarity_threshold=0.45,
        max_history_turns=10,
        max_tool_iterations=3,
    )


@pytest.mark.asyncio
async def test_query_rewriter_skips_turn_1_and_rewrites_with_history() -> None:
    llm = ScriptedLLMProvider(scripted_generates=["uuid4 random UUID generation in Python"])

    q1, u1 = await rewrite_query("How does uuid4 work?", [], llm)
    assert q1 == "How does uuid4 work?"
    assert llm.calls == 0
    assert u1.input_tokens == 0

    history = [
        ChatMessage(role="user", content="Tell me about Python uuid4."),
        ChatMessage(role="assistant", content="uuid4 generates random UUIDs."),
    ]
    q2, u2 = await rewrite_query("Is it safe for tokens?", history, llm)
    assert q2 == "uuid4 random UUID generation in Python"
    assert llm.calls == 1
    assert u2.output_tokens > 0


@pytest.mark.asyncio
async def test_retrieval_filters_inactive_and_low_score_and_deduplicates_citations() -> None:
    settings = _make_chat_settings()
    embedder = FakeLLMProvider(embedding_dim=3072)
    points = [
        SimpleNamespace(
            id="p1",
            score=0.88,
            payload={
                "is_active": True,
                "title": "UUID Docs",
                "url": "https://docs.example.com/uuid",
                "heading_path": "Functions",
                "text": "uuid4() creates a random UUID.",
                "document_id": "d1",
                "source_id": "s1",
            },
        ),
        SimpleNamespace(
            id="p2",
            score=0.72,
            payload={
                "is_active": True,
                "title": "UUID Docs",
                "url": "https://docs.example.com/uuid",
                "heading_path": "Functions",
                "text": "Another Functions chunk.",
                "document_id": "d1",
                "source_id": "s1",
            },
        ),
        SimpleNamespace(
            id="p3",
            score=0.95,
            payload={
                "is_active": False,
                "title": "Disabled",
                "url": "https://docs.example.com/old",
                "heading_path": "Old",
                "text": "Should be ignored because is_active=False.",
            },
        ),
        SimpleNamespace(
            id="p4",
            score=0.31,
            payload={
                "is_active": True,
                "title": "Weak Match",
                "url": "https://docs.example.com/weak",
                "heading_path": "Weak",
                "text": "Below threshold 0.45.",
            },
        ),
    ]
    qdrant = FakeQueryQdrant(points=points)

    result = await retrieve_context("uuid4", qdrant, embedder, settings)  # type: ignore[arg-type]
    assert result.has_sufficient_evidence is True
    assert [c.point_id for c in result.chunks] == ["p1", "p2"]
    assert len(result.citations) == 1
    assert result.citations[0].score == 0.88

    empty_qdrant = FakeQueryQdrant(points=[points[3]])
    empty_res = await retrieve_context("unrelated", empty_qdrant, embedder, settings)  # type: ignore[arg-type]
    assert empty_res.has_sufficient_evidence is False
    assert empty_res.chunks == []
    assert empty_res.citations == []


@pytest.mark.asyncio
async def test_stream_pipeline_ndjson_order_citations_and_persistence() -> None:
    db = FakeChatDB()
    settings = _make_chat_settings()
    embedder = FakeLLMProvider(embedding_dim=3072)
    llm = ScriptedLLMProvider(
        scripted_generates=[
            json.dumps({"action": "tool", "tool_name": "search_kb", "arguments": {"query": "uuid4"}}),
            json.dumps({"action": "answer"}),
        ],
        response_text="uuid4 generates random UUIDs [1].",
    )
    qdrant = FakeQueryQdrant(
        points=[
            SimpleNamespace(
                id="p1",
                score=0.85,
                payload={
                    "is_active": True,
                    "title": "Python uuid",
                    "url": "https://docs.python.org/3/library/uuid.html",
                    "heading_path": "uuid.uuid4",
                    "text": "Generate a random UUID.",
                    "document_id": "d1",
                    "source_id": "s1",
                },
            )
        ]
    )

    events: list[dict[str, Any]] = []
    async for ev in stream_chat_reply(
        user_id="user-123",
        conversation_id=None,
        user_message="How does uuid4 work?",
        db=db,  # type: ignore[arg-type]
        qdrant=qdrant,  # type: ignore[arg-type]
        llm_provider=llm,
        embedding_provider=embedder,
        settings=settings,
    ):
        events.append(ev)

    assert events[0]["type"] == "metadata"
    assert events[0]["abstained"] is False
    assert events[0]["tools_used"] == ["search_kb"]
    assert len(events[0]["citations"]) == 1
    assert events[-1]["type"] == "end"
    assert events[-1]["errored"] is False

    content_text = "".join(ev["delta"] for ev in events if ev["type"] == "content")
    assert content_text == "uuid4 generates random UUIDs [1]."

    assert len(db["conversations"].docs) == 1
    assert len(db["messages"].docs) == 2
    assert len(db["usage_logs"].docs) == 1


@pytest.mark.asyncio
async def test_stream_pipeline_abstains_honestly_when_no_chunks_pass_threshold() -> None:
    db = FakeChatDB()
    settings = _make_chat_settings()
    embedder = FakeLLMProvider(embedding_dim=3072)
    llm = ScriptedLLMProvider(
        scripted_generates=[
            json.dumps({"action": "tool", "tool_name": "search_kb", "arguments": {"query": "mars base"}}),
            json.dumps({"action": "answer"}),
        ],
        response_text="Hallucinated answer that must NEVER stream",
    )
    qdrant = FakeQueryQdrant(points=[])

    events: list[dict[str, Any]] = []
    async for ev in stream_chat_reply(
        user_id="user-123",
        conversation_id=None,
        user_message="When does Mars Base launch?",
        db=db,  # type: ignore[arg-type]
        qdrant=qdrant,  # type: ignore[arg-type]
        llm_provider=llm,
        embedding_provider=embedder,
        settings=settings,
    ):
        events.append(ev)

    assert events[0]["type"] == "metadata"
    assert events[0]["abstained"] is True
    assert events[0]["citations"] == []
    content_text = "".join(ev["delta"] for ev in events if ev["type"] == "content")
    assert content_text == settings.fallback_message
    assert events[-1]["type"] == "end"


@pytest.mark.asyncio
async def test_stream_pipeline_always_yields_end_on_llm_failure() -> None:
    class _BrokenStreamLLM(ScriptedLLMProvider):
        async def stream(self, system, messages, model=None, temperature=0.2) -> AsyncIterator[StreamEvent]:  # type: ignore[override]
            raise LLMTransientError("Upstream blew up")
            yield  # pragma: no cover

    db = FakeChatDB()
    settings = _make_chat_settings()
    embedder = FakeLLMProvider(embedding_dim=3072)
    llm = _BrokenStreamLLM(
        scripted_generates=[json.dumps({"action": "answer", "needs_kb": False})]
    )
    qdrant = FakeQueryQdrant(points=[])

    events: list[dict[str, Any]] = []
    async for ev in stream_chat_reply(
        user_id="user-1",
        conversation_id=None,
        user_message="Hello",
        db=db,  # type: ignore[arg-type]
        qdrant=qdrant,  # type: ignore[arg-type]
        llm_provider=llm,
        embedding_provider=embedder,
        settings=settings,
    ):
        events.append(ev)

    assert any(ev["type"] == "error" for ev in events)
    assert events[-1]["type"] == "end"
    assert events[-1]["errored"] is True


@pytest.mark.asyncio
async def test_capture_lead_and_webhook_dot_projection_and_ssrf_guard() -> None:
    db = FakeChatDB()
    lead = await run_capture_lead(
        db,  # type: ignore[arg-type]
        user_id="u1",
        conversation_id="c1",
        name="Naveen",
        email="Naveen@Example.com",
        phone="9999999999",
        notes="Interested in enterprise plan",
    )
    assert lead["status"] == "saved"
    assert db["leads"].docs[0]["email"] == "naveen@example.com"

    sample = {"customer": {"plan": "pro"}, "orders": [{"status": "shipped"}]}
    assert extract_json_path(sample, "customer.plan") == "pro"
    assert extract_json_path(sample, "orders.0.status") == "shipped"

    def _public_dns(host: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    def _handler(request: Any) -> HttpxResponse:
        assert request.headers["Authorization"] == "Bearer secret-tok"
        assert request.url.path == "/orders/42"
        assert request.url.params["include"] == "items"
        return HttpxResponse(
            200,
            json={"order": {"id": 42, "status": "shipped"}, "internal_debug": "hide-me"},
        )

    wh_doc = {
        "name": "get_order",
        "url": "https://api.example.com/orders/{order_id}",
        "method": "GET",
        "parameters": [
            {"name": "order_id", "type": "int", "location": "path", "required": True},
            {"name": "include", "type": "str", "location": "query", "required": False},
        ],
        "auth_type": "bearer",
        "auth_token": "secret-tok",
        "response_paths": ["order.status"],
    }

    with patch("app.core.ingestion.ssrf.socket.getaddrinfo", side_effect=_public_dns):
        async with AsyncClient(transport=MockTransport(_handler)) as http_client:
            res = await execute_webhook(
                wh_doc,
                {"order_id": "42", "include": "items"},
                client=http_client,
            )
    assert res["status_code"] == 200
    assert res["data"] == {"order.status": "shipped"}

    ssrf_wh = {**wh_doc, "url": "http://127.0.0.1:8001/admin/ping"}
    with pytest.raises(SSRFError):
        await execute_webhook(ssrf_wh, {"order_id": "42"})


@pytest.mark.asyncio
async def test_chat_routes_ownership_isolation_ndjson_headers_and_admin_webhook_ssrf() -> None:
    db = FakeChatDB()
    settings = _make_chat_settings()
    embedder = FakeLLMProvider(embedding_dim=3072)
    llm = ScriptedLLMProvider(
        scripted_generates=[
            json.dumps({"action": "answer", "needs_kb": False}),
            "Python UUID Summary",
        ],
        response_text="Hi there! How can I help?",
    )
    qdrant = FakeQueryQdrant(points=[])

    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "alice@example.com",
            "name": "Alice",
            "password_hash": hash_password("alice-pass-123"),
            "role": "user",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )
    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "bob@example.com",
            "name": "Bob",
            "password_hash": hash_password("bob-pass-123"),
            "role": "user",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )
    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "admin@example.com",
            "name": "Admin",
            "password_hash": hash_password("admin-pass-123"),
            "role": "admin",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )

    app = create_app(settings=settings)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_qdrant] = lambda: qdrant
    app.dependency_overrides[get_llm] = lambda: llm
    app.dependency_overrides[get_embedder] = lambda: embedder

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Alice logs in and sends a chat message
        await client.post("/auth/login", json={"email": "alice@example.com", "password": "alice-pass-123"})
        send_resp = await client.post("/chat/send", json={"message": "Hello!"})
        assert send_resp.status_code == 200
        assert send_resp.headers["content-type"].startswith("application/x-ndjson")
        assert send_resp.headers["x-accel-buffering"] == "no"
        assert send_resp.headers["cache-control"] == "no-cache"

        lines = [json.loads(line) for line in send_resp.text.strip().splitlines()]
        assert lines[0]["type"] == "metadata"
        assert lines[-1]["type"] == "end"
        conv_id = lines[0]["conversation_id"]
        msg_id = lines[0]["message_id"]

        # Alice can list, title, and submit feedback
        assert len((await client.get("/chat/sessions")).json()) == 1
        title_resp = await client.post(f"/chat/sessions/{conv_id}/title")
        assert title_resp.status_code == 200
        fb_resp = await client.post(
            f"/chat/messages/{msg_id}/feedback",
            json={"rating": "up", "comment": "Helpful"},
        )
        assert fb_resp.status_code == 200

        # Bob CANNOT read, title, feedback, or delete Alice's conversation
        client.cookies.clear()
        await client.post("/auth/login", json={"email": "bob@example.com", "password": "bob-pass-123"})
        assert (await client.get(f"/chat/sessions/{conv_id}")).status_code == 403
        assert (await client.delete(f"/chat/sessions/{conv_id}")).status_code == 403
        assert (await client.post(f"/chat/sessions/{conv_id}/title")).status_code == 403
        assert (
            await client.post(f"/chat/messages/{msg_id}/feedback", json={"rating": "down"})
        ).status_code == 403
        assert (await client.get("/admin/webhooks")).status_code == 403

        # Admin webhook creation blocks SSRF URLs
        client.cookies.clear()
        await client.post("/auth/login", json={"email": "admin@example.com", "password": "admin-pass-123"})
        bad_wh = await client.post(
            "/admin/webhooks",
            json={
                "name": "bad_internal",
                "url": "http://169.254.169.254/latest/meta-data",
                "method": "GET",
            },
        )
        assert bad_wh.status_code == 400
