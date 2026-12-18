from collections.abc import AsyncIterator
import hashlib
import math

from app.core.llm.base import (
    ChatMessage,
    LLMProvider,
    LLMResponse,
    LLMTransientError,
    StreamEvent,
    TokenUsage,
    validate_embedding_dimensions,
)
from app.core.llm.pricing import compute_cost_inr, compute_cost_usd


class FakeLLMProvider(LLMProvider):
    """Deterministic in-memory LLM/embedding adapter for fast offline pytest suites."""

    provider_name = "fake"

    def __init__(
        self,
        *,
        response_text: str = "This is a deterministic fake response.",
        model_name: str = "fake-llm",
        embedding_dim: int = 3072,
        returned_embedding_dim: int | None = None,
        fail_times: int = 0,
        fail_exception: Exception | None = None,
        fail_mid_stream_after_tokens: int | None = None,
        usd_to_inr_rate: float = 85.0,
    ) -> None:
        self.response_text = response_text
        self.model_name = model_name
        self.embedding_dim = embedding_dim
        self.returned_embedding_dim = returned_embedding_dim or embedding_dim
        self.fail_times = fail_times
        self.fail_exception = fail_exception or LLMTransientError("Simulated transient failure")
        self.fail_mid_stream_after_tokens = fail_mid_stream_after_tokens
        self.usd_to_inr_rate = usd_to_inr_rate
        self.calls: int = 0

    def _estimate_usage(self, system: str, messages: list[ChatMessage], output: str) -> TokenUsage:
        input_words = len(system.split()) + sum(len(m.content.split()) for m in messages)
        output_words = len(output.split())
        cost_usd = compute_cost_usd(self.model_name, input_words, output_words)
        return TokenUsage(
            input_tokens=input_words,
            output_tokens=output_words,
            cost_usd=cost_usd,
            cost_inr=compute_cost_inr(cost_usd, self.usd_to_inr_rate),
        )

    async def generate(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.fail_exception

        target_model = model or self.model_name
        usage = self._estimate_usage(system, messages, self.response_text)
        return LLMResponse(
            text=self.response_text,
            usage=usage,
            model=target_model,
            provider=self.provider_name,
            latency_ms=1,
        )

    async def stream(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> AsyncIterator[StreamEvent]:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise self.fail_exception

        words = self.response_text.split()
        for idx, word in enumerate(words):
            if (
                self.fail_mid_stream_after_tokens is not None
                and idx >= self.fail_mid_stream_after_tokens
            ):
                yield StreamEvent(type="error", error="Simulated mid-stream interruption")
                return
            delta = word if idx == 0 else f" {word}"
            yield StreamEvent(type="text", delta=delta)

        usage = self._estimate_usage(system, messages, self.response_text)
        yield StreamEvent(type="usage", usage=usage)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        vectors: list[list[float]] = []
        dim = self.returned_embedding_dim
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            raw = [
                ((digest[i % len(digest)] / 255.0) * 2.0) - 1.0
                for i in range(dim)
            ]
            norm = math.sqrt(sum(v * v for v in raw)) or 1.0
            vectors.append([v / norm for v in raw])

        return validate_embedding_dimensions(
            vectors,
            expected_dim=self.embedding_dim,
            provider=self.provider_name,
        )
