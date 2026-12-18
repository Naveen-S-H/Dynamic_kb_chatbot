from collections.abc import AsyncIterator
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.core.llm.base import (
    ChatMessage,
    LLMEmbeddingDimensionError,
    LLMProvider,
    LLMProviderError,
    LLMTransientError,
    StreamEvent,
    retry_transient_async,
)
from app.core.llm.factory import (
    get_embedding_provider,
    get_llm_provider,
    stream_with_fallback,
)
from app.core.llm.fake import FakeLLMProvider
from app.core.llm.gemini import GeminiProvider, _to_gemini_contents
from app.core.llm.groq_provider import GroqProvider
from app.core.llm.pricing import compute_cost_inr, compute_cost_usd, log_usage


def _make_llm_settings() -> Settings:
    return Settings(
        _env_file=None,
        mongo_url="mongodb://localhost:27017",
        mongo_db_name="test_db",
        qdrant_url="http://localhost:6335",
        qdrant_api_key="test-key",
        qdrant_collection="test_collection",
        google_api_key="test-google-key",
        groq_api_key="test-groq-key",
        auth_secret_key="test-auth-secret",
        embedding_dim=3072,
        llm_timeout_sec=5.0,
        llm_max_retries=1,
    )


@pytest.mark.asyncio
async def test_fake_provider_generate_and_stream_event_order() -> None:
    provider = FakeLLMProvider(
        response_text="Hello dynamic knowledge base",
        embedding_dim=3072,
    )
    messages = [ChatMessage(role="user", content="Say hello")]

    gen_resp = await provider.generate(system="Be concise.", messages=messages)
    assert gen_resp.text == "Hello dynamic knowledge base"
    assert gen_resp.provider == "fake"
    assert gen_resp.usage.input_tokens == 4
    assert gen_resp.usage.output_tokens == 4

    events: list[StreamEvent] = []
    async for event in provider.stream(system="Be concise.", messages=messages):
        events.append(event)

    assert len(events) >= 2
    assert all(ev.type == "text" for ev in events[:-1])
    assert events[-1].type == "usage"
    assert events[-1].usage is not None
    assert "".join(ev.delta for ev in events[:-1]) == "Hello dynamic knowledge base"


def test_compute_cost_usd_and_inr_accuracy() -> None:
    # gemini-2.5-flash: $0.15 / 1M input, $0.60 / 1M output
    cost = compute_cost_usd("gemini-2.5-flash", input_tokens=1_000_000, output_tokens=500_000)
    assert math.isclose(cost, 0.45, rel_tol=1e-9)
    assert math.isclose(compute_cost_inr(cost, usd_to_inr_rate=85.0), 38.25, rel_tol=1e-9)

    # Micro-cost check matching live Gemini token counts (22 in, 34 out)
    micro_usd = compute_cost_usd("gemini-2.5-flash", input_tokens=22, output_tokens=34)
    assert math.isclose(micro_usd, 0.00002370, rel_tol=1e-9)
    assert math.isclose(compute_cost_inr(micro_usd, 85.0), 0.0020145, rel_tol=1e-9)

    # Strips optional Google "models/" prefix
    prefixed_cost = compute_cost_usd(
        "models/gemini-2.5-flash",
        input_tokens=100_000,
        output_tokens=50_000,
    )
    assert math.isclose(prefixed_cost, 0.045, rel_tol=1e-9)

    # Groq llama-3.3-70b-versatile: $0.59 / 1M input, $0.79 / 1M output
    groq_cost = compute_cost_usd(
        "llama-3.3-70b-versatile",
        input_tokens=500_000,
        output_tokens=1_000_000,
    )
    assert math.isclose(groq_cost, 1.085, rel_tol=1e-9)

    # Unknown model defaults cleanly to 0.0
    assert compute_cost_usd("unknown-model-x", 1000, 1000) == 0.0


@pytest.mark.asyncio
async def test_log_usage_persists_expected_fields() -> None:
    usage_collection = SimpleNamespace(insert_one=AsyncMock())
    fake_db = {"usage_logs": usage_collection}

    await log_usage(
        fake_db,  # type: ignore[arg-type]
        user_id="user-1",
        conversation_id="conv-1",
        provider="gemini",
        model="gemini-2.5-flash",
        input_tokens=120,
        output_tokens=45,
        cost_usd=0.000045,
        cost_inr=0.003825,
        latency_ms=210,
    )

    usage_collection.insert_one.assert_awaited_once()
    doc = usage_collection.insert_one.call_args.args[0]
    assert doc["user_id"] == "user-1"
    assert doc["conversation_id"] == "conv-1"
    assert doc["provider"] == "gemini"
    assert doc["model"] == "gemini-2.5-flash"
    assert doc["input_tokens"] == 120
    assert doc["output_tokens"] == 45
    assert doc["cost_usd"] == 0.000045
    assert doc["cost_inr"] == 0.003825
    assert doc["latency_ms"] == 210
    assert doc["created_at"] is not None


@pytest.mark.asyncio
async def test_embed_validates_dimension_and_normalizes_vectors() -> None:
    ok_provider = FakeLLMProvider(embedding_dim=3072)
    vectors = await ok_provider.embed(["hello", "world"])
    assert len(vectors) == 2
    assert len(vectors[0]) == 3072
    norm = math.sqrt(sum(x * x for x in vectors[0]))
    assert math.isclose(norm, 1.0, rel_tol=1e-6)

    bad_provider = FakeLLMProvider(embedding_dim=3072, returned_embedding_dim=768)
    with pytest.raises(LLMEmbeddingDimensionError, match="expected 3072"):
        await bad_provider.embed(["hello"])


@pytest.mark.asyncio
async def test_gemini_role_normalization_and_groq_embed_not_implemented() -> None:
    merged_system, contents = _to_gemini_contents(
        "Core system prompt",
        [
            ChatMessage(role="system", content="Extra policy"),
            ChatMessage(role="user", content="Hi"),
            ChatMessage(role="assistant", content="Hello!"),
        ],
    )
    assert merged_system == "Core system prompt\n\nExtra policy"
    assert [c.role for c in contents] == ["user", "model"]

    settings = _make_llm_settings()
    assert isinstance(get_llm_provider("gemini", settings), GeminiProvider)
    assert isinstance(get_llm_provider("groq", settings), GroqProvider)
    assert isinstance(get_embedding_provider(settings), GeminiProvider)

    groq_provider = GroqProvider(settings=settings, client=SimpleNamespace())  # type: ignore[arg-type]
    with pytest.raises(NotImplementedError, match="Groq does not support embeddings"):
        await groq_provider.embed(["hello"])


@pytest.mark.asyncio
async def test_retry_transient_async_retries_transient_only() -> None:
    attempts = 0

    async def _flaky_transient() -> str:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise LLMTransientError("429 rate limit")
        return "recovered"

    result = await retry_transient_async(
        _flaky_transient,
        max_retries=1,
        timeout_sec=2.0,
        base_backoff_sec=0.01,
    )
    assert result == "recovered"
    assert attempts == 2

    perm_attempts = 0

    async def _permanent_failure() -> str:
        nonlocal perm_attempts
        perm_attempts += 1
        raise LLMProviderError("400 bad request", transient=False)

    with pytest.raises(LLMProviderError, match="400 bad request"):
        await retry_transient_async(
            _permanent_failure,
            max_retries=2,
            timeout_sec=2.0,
            base_backoff_sec=0.01,
        )
    assert perm_attempts == 1


@pytest.mark.asyncio
async def test_stream_with_fallback_switches_before_first_token_only() -> None:
    primary = FakeLLMProvider(
        fail_times=1,
        fail_exception=LLMTransientError("Upstream 503"),
    )
    fallback = FakeLLMProvider(response_text="Fallback answer works")
    messages = [ChatMessage(role="user", content="Ping")]

    events: list[StreamEvent] = []
    async for ev in stream_with_fallback(primary, fallback, "System", messages):
        events.append(ev)

    assert primary.calls == 1
    assert fallback.calls == 1
    assert "".join(ev.delta for ev in events if ev.type == "text") == "Fallback answer works"
    assert events[-1].type == "usage"


class _MidStreamRaisingProvider(LLMProvider):
    provider_name = "mid-fail"

    async def generate(self, system, messages, model=None, temperature=0.2):  # type: ignore[override]
        raise NotImplementedError

    async def stream(  # type: ignore[override]
        self, system, messages, model=None, temperature=0.2
    ) -> AsyncIterator[StreamEvent]:
        yield StreamEvent(type="text", delta="Partial")
        raise LLMTransientError("Connection dropped mid-stream")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


@pytest.mark.asyncio
async def test_stream_with_fallback_does_not_fallback_after_first_token() -> None:
    primary = _MidStreamRaisingProvider()
    fallback = FakeLLMProvider(response_text="Should never run")
    messages = [ChatMessage(role="user", content="Ping")]

    events: list[StreamEvent] = []
    async for ev in stream_with_fallback(primary, fallback, "System", messages):
        events.append(ev)

    assert fallback.calls == 0
    assert events[0].type == "text" and events[0].delta == "Partial"
    assert events[-1].type == "error"
    assert "Connection dropped mid-stream" in (events[-1].error or "")
