from collections.abc import AsyncIterator
import logging

from app.config import Settings
from app.core.llm.base import (
    ChatMessage,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    StreamEvent,
)
from app.core.llm.gemini import GeminiProvider
from app.core.llm.groq_provider import GroqProvider

logger = logging.getLogger(__name__)


def get_llm_provider(provider_name: str | None, settings: Settings) -> LLMProvider:
    """Instantiate a chat/generation LLMProvider by name or default config."""
    selected = (provider_name or settings.default_llm_provider).strip().lower()
    if selected == "gemini":
        return GeminiProvider(settings=settings)
    if selected == "groq":
        return GroqProvider(settings=settings)
    raise ValueError(f"Unsupported LLM provider: '{selected}'")


def get_embedding_provider(settings: Settings) -> LLMProvider:
    """Instantiate the configured embedding provider (locked per collection)."""
    selected = settings.embedding_provider.strip().lower()
    if selected == "gemini":
        return GeminiProvider(settings=settings)
    raise ValueError(f"Unsupported embedding provider: '{selected}'")


async def generate_with_fallback(
    primary: LLMProvider,
    fallback: LLMProvider | None,
    system: str,
    messages: list[ChatMessage],
    *,
    model: str | None = None,
    temperature: float = 0.2,
) -> LLMResponse:
    """Run non-streaming generation with fallback on provider errors."""
    try:
        return await primary.generate(
            system=system,
            messages=messages,
            model=model,
            temperature=temperature,
        )
    except LLMProviderError as exc:
        if fallback is None:
            raise
        logger.warning(
            "Primary LLM '%s' failed (%s); falling back to '%s'",
            primary.provider_name,
            exc,
            fallback.provider_name,
        )
        return await fallback.generate(
            system=system,
            messages=messages,
            model=None,
            temperature=temperature,
        )


async def stream_with_fallback(
    primary: LLMProvider,
    fallback: LLMProvider | None,
    system: str,
    messages: list[ChatMessage],
    *,
    model: str | None = None,
    temperature: float = 0.2,
) -> AsyncIterator[StreamEvent]:
    """Stream from primary, falling back ONLY if primary fails before emitting text."""
    emitted_text = False
    try:
        async for event in primary.stream(
            system=system,
            messages=messages,
            model=model,
            temperature=temperature,
        ):
            if event.type == "text" and event.delta:
                emitted_text = True
            yield event
        return
    except LLMProviderError as exc:
        if emitted_text or fallback is None:
            yield StreamEvent(type="error", error=str(exc))
            return
        logger.warning(
            "Primary LLM '%s' failed before first token (%s); falling back to '%s'",
            primary.provider_name,
            exc,
            fallback.provider_name,
        )

    try:
        async for event in fallback.stream(
            system=system,
            messages=messages,
            model=None,
            temperature=temperature,
        ):
            yield event
    except LLMProviderError as exc:
        yield StreamEvent(type="error", error=str(exc))
