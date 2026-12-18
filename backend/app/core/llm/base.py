from abc import ABC, abstractmethod
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import time
from typing import Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class ChatMessage(BaseModel):
    """Provider-agnostic chat message using standard OpenAI-style roles."""

    role: Literal["system", "user", "assistant"]
    content: str


class TokenUsage(BaseModel):
    """Normalized token counts and USD/INR cost for one LLM or embedding call."""

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    cost_inr: float = Field(default=0.0, ge=0.0)


class LLMResponse(BaseModel):
    """Normalized non-streaming generation response."""

    text: str
    usage: TokenUsage
    model: str
    provider: str
    latency_ms: int = Field(ge=0)


class StreamEvent(BaseModel):
    """Normalized event emitted during streaming generation."""

    type: Literal["text", "usage", "error"]
    delta: str = ""
    usage: TokenUsage | None = None
    error: str | None = None


class LLMProviderError(Exception):
    """Base exception for provider failures."""

    def __init__(self, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.transient = transient


class LLMTransientError(LLMProviderError):
    """Retryable error (rate limit 429, 5xx upstream failure, or timeout)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, transient=True)


class LLMEmbeddingDimensionError(LLMProviderError):
    """Raised when returned embeddings do not match the collection dimension."""


class LLMProvider(ABC):
    """Abstract adapter interface implemented by every LLM/embedding provider."""

    provider_name: str

    @abstractmethod
    async def generate(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        """Generate a complete response from the model."""

    @abstractmethod
    def stream(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> AsyncIterator[StreamEvent]:
        """Stream normalized text deltas followed by a final usage or error event."""

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Generate dense vector embeddings for a batch of input texts."""


def elapsed_ms(start_perf: float) -> int:
    """Return elapsed integer milliseconds since `start_perf`."""
    return max(0, int(round((time.perf_counter() - start_perf) * 1000)))


def validate_embedding_dimensions(
    vectors: list[list[float]],
    expected_dim: int,
    provider: str,
) -> list[list[float]]:
    """Fail fast if any returned embedding vector mismatches expected_dim."""
    for idx, vec in enumerate(vectors):
        if len(vec) != expected_dim:
            raise LLMEmbeddingDimensionError(
                f"Provider '{provider}' returned embedding[{idx}] with dimension "
                f"{len(vec)}, expected {expected_dim}."
            )
    return vectors


async def retry_transient_async(
    operation: Callable[[], Awaitable[T]],
    *,
    max_retries: int,
    timeout_sec: float,
    base_backoff_sec: float = 0.5,
) -> T:
    """Execute an async operation with per-attempt timeout and transient retry backoff."""
    attempt = 0
    while True:
        try:
            return await asyncio.wait_for(operation(), timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            if attempt >= max_retries:
                raise LLMTransientError(
                    f"LLM call timed out after {timeout_sec}s"
                ) from exc
        except LLMTransientError:
            if attempt >= max_retries:
                raise

        await asyncio.sleep(base_backoff_sec * (2**attempt))
        attempt += 1
