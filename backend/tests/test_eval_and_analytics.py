from datetime import datetime, timedelta, timezone
import json
import math
from types import SimpleNamespace
from typing import Any

from bson import ObjectId
from httpx import ASGITransport, AsyncClient
import pytest

from app.config import Settings
from app.core.llm.base import ChatMessage, LLMResponse
from app.core.llm.fake import FakeLLMProvider
from app.core.security.passwords import hash_password
from app.deps import get_db
from app.main import create_app
from eval.run_eval import (
    DEFAULT_DATASET_PATH,
    EvalCase,
    EvalCaseResult,
    compute_eval_summary,
    evaluate_dataset,
    load_eval_cases,
    percentile,
)


class _AnalyticsCollection:
    def __init__(self) -> None:
        self.docs: list[dict[str, Any]] = []

    def _matches(self, doc: dict[str, Any], query: dict[str, Any]) -> bool:
        for key, cond in query.items():
            val = doc.get(key)
            if isinstance(cond, dict) and "$gte" in cond:
                if val is None or val < cond["$gte"]:
                    return False
            elif val != cond:
                return False
        return True

    async def insert_one(self, document: dict[str, Any]) -> SimpleNamespace:
        stored = dict(document)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self.docs:
            if self._matches(doc, query):
                return dict(doc)
        return None

    def find(self, query: dict[str, Any]) -> "_AnalyticsCursor":
        return _AnalyticsCursor([dict(d) for d in self.docs if self._matches(d, query)])

    async def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> SimpleNamespace:
        for doc in self.docs:
            if self._matches(doc, query):
                if "$set" in update:
                    doc.update(update["$set"])
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    async def delete_many(self, query: dict[str, Any]) -> SimpleNamespace:
        before = len(self.docs)
        self.docs = [d for d in self.docs if not self._matches(d, query)]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    async def count_documents(self, query: dict[str, Any]) -> int:
        return sum(1 for d in self.docs if self._matches(d, query))

    def aggregate(self, pipeline: list[dict[str, Any]]) -> "_AnalyticsCursor":
        rows = list(self.docs)
        for stage in pipeline:
            if "$match" in stage:
                rows = [r for r in rows if self._matches(r, stage["$match"])]
            elif "$group" in stage:
                if not rows:
                    return _AnalyticsCursor([])
                spec = stage["$group"]
                grouped: dict[str, Any] = {"_id": spec.get("_id")}
                for out_field, expr in spec.items():
                    if out_field == "_id":
                        continue
                    if "$sum" in expr:
                        src = expr["$sum"].lstrip("$")
                        grouped[out_field] = sum(float(r.get(src, 0) or 0) for r in rows)
                    elif "$avg" in expr:
                        src = expr["$avg"].lstrip("$")
                        vals = [float(r.get(src, 0) or 0) for r in rows]
                        grouped[out_field] = sum(vals) / len(vals)
                rows = [grouped]
        return _AnalyticsCursor(rows)


class _AnalyticsCursor:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def sort(self, field: str, direction: int) -> "_AnalyticsCursor":
        self._items.sort(key=lambda d: d.get(field), reverse=(direction < 0))
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        if length is None:
            return list(self._items)
        return list(self._items[:length])


class FakeAnalyticsDB:
    def __init__(self) -> None:
        self._cols = {
            "users": _AnalyticsCollection(),
            "settings": _AnalyticsCollection(),
            "webhooks": _AnalyticsCollection(),
            "conversations": _AnalyticsCollection(),
            "messages": _AnalyticsCollection(),
            "leads": _AnalyticsCollection(),
            "usage_logs": _AnalyticsCollection(),
        }

    def __getitem__(self, name: str) -> _AnalyticsCollection:
        return self._cols[name]


class _StubQdrant:
    async def query_points(
        self,
        collection_name: str,
        query: list[float],
        query_filter: Any = None,
        limit: int = 5,
        with_payload: bool = True,
    ) -> SimpleNamespace:
        # Return empty if caller is testing an unanswerable prompt? Controlled per test instance.
        return SimpleNamespace(points=[])


class _FixedHitsQdrant:
    def __init__(self, hits_by_call: list[list[SimpleNamespace]]) -> None:
        self._hits = list(hits_by_call)

    async def query_points(self, **kwargs: Any) -> SimpleNamespace:
        pts = self._hits.pop(0) if self._hits else []
        return SimpleNamespace(points=pts)


class _ScriptedEvalLLM(FakeLLMProvider):
    def __init__(self, generates: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._generates = list(generates)

    async def generate(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        self.calls += 1
        text = self._generates.pop(0) if self._generates else self.response_text
        usage = self._estimate_usage(system, messages, text)
        return LLMResponse(
            text=text,
            usage=usage,
            model=model or self.model_name,
            provider=self.provider_name,
            latency_ms=1,
        )


def _make_settings() -> Settings:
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
        similarity_threshold=0.45,
    )


def test_eval_dataset_schema_and_counts() -> None:
    cases = load_eval_cases(DEFAULT_DATASET_PATH)
    assert len(cases) >= 20
    categories = {c.category for c in cases}
    assert categories == {"direct", "followup", "unanswerable"}
    assert sum(1 for c in cases if c.should_abstain) >= 5
    assert sum(1 for c in cases if c.category == "followup" and len(c.history) > 0) >= 4


def test_percentile_and_eval_summary_math() -> None:
    assert percentile([], 95) == 0.0
    latencies = [100.0, 200.0, 300.0, 400.0, 500.0, 600.0, 700.0, 800.0, 900.0, 1000.0]
    assert percentile(latencies, 50) == 500.0
    assert percentile(latencies, 95) == 1000.0

    results = [
        EvalCaseResult(
            id="1",
            category="direct",
            should_abstain=False,
            passed=True,
            recall_hit=True,
            citation_hit=True,
            keyword_hit=True,
            latency_ms=100,
            cost_usd=0.001,
            cost_inr=0.085,
        ),
        EvalCaseResult(
            id="2",
            category="followup",
            should_abstain=False,
            passed=False,
            recall_hit=True,
            citation_hit=False,
            keyword_hit=False,
            latency_ms=200,
            cost_usd=0.002,
            cost_inr=0.17,
        ),
        EvalCaseResult(
            id="3",
            category="unanswerable",
            should_abstain=True,
            passed=True,
            abstention_correct=True,
            latency_ms=300,
            cost_usd=0.0,
            cost_inr=0.0,
        ),
    ]
    summary = compute_eval_summary(results, mode="full")
    assert summary["passed_cases"] == 2
    assert summary["retrieval_recall_at_k"] == 100.0
    assert summary["citation_accuracy"] == 50.0
    assert summary["keyword_grounding_rate"] == 50.0
    assert summary["abstention_accuracy"] == 100.0
    assert summary["p50_latency_ms"] == 200.0
    assert summary["p95_latency_ms"] == 300.0
    assert math.isclose(summary["avg_cost_usd"], 0.001, rel_tol=1e-9)


@pytest.mark.asyncio
async def test_evaluate_dataset_retrieval_and_full_with_fake_llm() -> None:
    settings = _make_settings()
    embedder = FakeLLMProvider(embedding_dim=3072)
    hit = SimpleNamespace(
        id="p1",
        score=0.82,
        payload={
            "is_active": True,
            "title": "UUID Docs",
            "url": "https://docs.python.org/3/library/uuid.html",
            "heading_path": "uuid4",
            "text": "uuid4 generates a random UUID.",
        },
    )

    cases = [
        EvalCase(
            id="d1",
            category="direct",
            question="How does uuid4 work?",
            expected_urls=["https://docs.python.org/3/library/uuid.html"],
            expected_keywords=["random"],
            should_abstain=False,
        ),
        EvalCase(
            id="u1",
            category="unanswerable",
            question="When does Mars Base open?",
            should_abstain=True,
        ),
    ]

    # Retrieval mode
    ret_qdrant = _FixedHitsQdrant([[hit], []])
    ret_results, ret_summary = await evaluate_dataset(
        cases,
        mode="retrieval",
        db=None,
        qdrant=ret_qdrant,  # type: ignore[arg-type]
        llm_provider=FakeLLMProvider(),
        embedding_provider=embedder,
        settings=settings,
    )
    assert len(ret_results) == 2
    assert ret_summary["retrieval_recall_at_k"] == 100.0
    assert ret_summary["abstention_accuracy"] == 100.0

    # Full mode: case 1 (diag retrieval + planner search_kb + planner answer),
    # case 2 (diag retrieval + planner search_kb -> abstains cleanly)
    db = FakeAnalyticsDB()
    full_qdrant = _FixedHitsQdrant([[hit], [hit], [], []])
    full_llm = _ScriptedEvalLLM(
        generates=[
            json.dumps({"action": "tool", "tool_name": "search_kb", "arguments": {"query": "uuid4"}}),
            json.dumps({"action": "answer"}),
            json.dumps({"action": "tool", "tool_name": "search_kb", "arguments": {"query": "mars"}}),
            json.dumps({"action": "answer"}),
        ],
        response_text="uuid4 generates a random UUID [1].",
    )
    full_results, full_summary = await evaluate_dataset(
        cases,
        mode="full",
        db=db,  # type: ignore[arg-type]
        qdrant=full_qdrant,  # type: ignore[arg-type]
        llm_provider=full_llm,
        embedding_provider=embedder,
        settings=settings,
    )
    assert full_summary["passed_cases"] == 2
    assert full_summary["citation_accuracy"] == 100.0
    assert full_summary["keyword_grounding_rate"] == 100.0
    assert full_summary["abstention_accuracy"] == 100.0
    assert full_results[0].passed and full_results[1].passed


@pytest.mark.asyncio
async def test_admin_analytics_enforces_rbac_and_aggregates_time_window() -> None:
    db = FakeAnalyticsDB()
    settings = _make_settings()
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=20)

    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "user@example.com",
            "name": "User",
            "password_hash": hash_password("user-pass-123"),
            "role": "user",
            "is_active": True,
            "created_at": now,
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
            "created_at": now,
        }
    )

    # Recent records (within 7 days) + 1 stale record (20 days old)
    await db["conversations"].insert_one({"created_at": now})
    await db["conversations"].insert_one({"created_at": old})
    await db["messages"].insert_one({"created_at": now})
    await db["messages"].insert_one({"created_at": now})
    await db["leads"].insert_one({"created_at": now})
    await db["usage_logs"].insert_one(
        {
            "input_tokens": 100,
            "output_tokens": 50,
            "cost_usd": 0.001,
            "cost_inr": 0.085,
            "latency_ms": 200,
            "created_at": now,
        }
    )
    await db["usage_logs"].insert_one(
        {
            "input_tokens": 200,
            "output_tokens": 100,
            "cost_usd": 0.002,
            "cost_inr": 0.17,
            "latency_ms": 400,
            "created_at": now,
        }
    )
    await db["usage_logs"].insert_one(
        {
            "input_tokens": 9999,
            "output_tokens": 9999,
            "cost_usd": 9.99,
            "cost_inr": 849.15,
            "latency_ms": 9999,
            "created_at": old,
        }
    )

    app = create_app(settings=settings)
    app.dependency_overrides[get_db] = lambda: db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/auth/login", json={"email": "user@example.com", "password": "user-pass-123"})
        assert (await client.get("/admin/analytics?days=7")).status_code == 403

        client.cookies.clear()
        await client.post("/auth/login", json={"email": "admin@example.com", "password": "admin-pass-123"})
        resp = await client.get("/admin/analytics?days=7")
        assert resp.status_code == 200
        body = resp.json()
        assert body["days"] == 7
        assert body["total_conversations"] == 1
        assert body["total_messages"] == 2
        assert body["total_leads"] == 1
        assert body["total_input_tokens"] == 300
        assert body["total_output_tokens"] == 150
        assert math.isclose(body["total_cost_usd"], 0.003, rel_tol=1e-9)
        assert math.isclose(body["total_cost_inr"], 0.255, rel_tol=1e-9)
        assert body["avg_latency_ms"] == 300.0
