import asyncio
from collections.abc import AsyncIterator
import logging
import time
from typing import Any

import groq
from groq import AsyncGroq

from app.config import Settings
from app.core.llm.base import (
    ChatMessage,
    LLMProvider,
    LLMProviderError,
    LLMResponse,
    LLMTransientError,
    StreamEvent,
    TokenUsage,
    elapsed_ms,
    retry_transient_async,
)
from app.core.llm.pricing import compute_cost_inr, compute_cost_usd

logger = logging.getLogger(__name__)


def _translate_groq_error(exc: Exception) -> LLMProviderError:
    """Map Groq SDK exceptions into normalized transient vs permanent errors."""
    if isinstance(exc, LLMProviderError):
        return exc
    if isinstance(
        exc,
        (
            groq.RateLimitError,
            groq.InternalServerError,
            groq.APIConnectionError,
            groq.APITimeoutError,
            TimeoutError,
            asyncio.TimeoutError,
        ),
    ):
        return LLMTransientError(f"Groq transient error: {exc}")
    if isinstance(exc, groq.APIStatusError):
        if exc.status_code == 429 or exc.status_code >= 500:
            return LLMTransientError(f"Groq transient API error ({exc.status_code}): {exc}")
        return LLMProviderError(f"Groq API error ({exc.status_code}): {exc}", transient=False)
    return LLMProviderError(f"Groq unexpected error: {exc}", transient=False)


def _to_groq_messages(system: str, messages: list[ChatMessage]) -> list[dict[str, str]]:
    """Build OpenAI/Groq-compatible message dicts."""
    payload: list[dict[str, str]] = []
    if system and system.strip():
        payload.append({"role": "system", "content": system.strip()})
    for msg in messages:
        payload.append({"role": msg.role, "content": msg.content})
    if not any(m["role"] != "system" for m in payload):
        raise LLMProviderError("At least one user or assistant message is required.")
    return payload


def _extract_groq_usage(usage_obj: Any, model: str, usd_to_inr_rate: float) -> TokenUsage:
    input_tokens = int(getattr(usage_obj, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage_obj, "completion_tokens", 0) or 0)
    cost_usd = compute_cost_usd(model, input_tokens, output_tokens)
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        cost_inr=compute_cost_inr(cost_usd, usd_to_inr_rate),
    )


class GroqProvider(LLMProvider):
    """Groq adapter for fast open-weights chat completion and streaming."""

    provider_name = "groq"

    def __init__(
        self,
        settings: Settings,
        client: AsyncGroq | None = None,
    ) -> None:
        if client is None and not settings.groq_api_key.strip():
            raise LLMProviderError("GROQ_API_KEY is not configured.")
        self._default_model = settings.groq_model
        self._timeout_sec = settings.llm_timeout_sec
        self._max_retries = settings.llm_max_retries
        self._usd_to_inr_rate = settings.usd_to_inr_rate
        self._client = client or AsyncGroq(
            api_key=settings.groq_api_key,
            timeout=settings.llm_timeout_sec,
            max_retries=0,  # Retries are managed uniformly by retry_transient_async.
        )

    async def generate(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        target_model = model or self._default_model
        groq_messages = _to_groq_messages(system, messages)
        start = time.perf_counter()

        async def _call() -> Any:
            try:
                return await self._client.chat.completions.create(
                    model=target_model,
                    messages=groq_messages,  # type: ignore[arg-type]
                    temperature=temperature,
                    stream=False,
                )
            except Exception as exc:
                raise _translate_groq_error(exc) from exc

        response = await retry_transient_async(
            _call,
            max_retries=self._max_retries,
            timeout_sec=self._timeout_sec,
        )
        choices = getattr(response, "choices", None) or []
        text = (choices[0].message.content or "") if choices else ""
        usage = _extract_groq_usage(
            getattr(response, "usage", None),
            target_model,
            self._usd_to_inr_rate,
        )

        return LLMResponse(
            text=text,
            usage=usage,
            model=target_model,
            provider=self.provider_name,
            latency_ms=elapsed_ms(start),
        )

    async def stream(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> AsyncIterator[StreamEvent]:
        target_model = model or self._default_model
        groq_messages = _to_groq_messages(system, messages)

        async def _open_and_prime() -> tuple[AsyncIterator[Any], Any | None]:
            try:
                stream_iter = await self._client.chat.completions.create(
                    model=target_model,
                    messages=groq_messages,  # type: ignore[arg-type]
                    temperature=temperature,
                    stream=True,
                )
                first_chunk = await anext(stream_iter, None)
                return stream_iter, first_chunk
            except Exception as exc:
                raise _translate_groq_error(exc) from exc

        stream_iter, first_chunk = await retry_transient_async(
            _open_and_prime,
            max_retries=self._max_retries,
            timeout_sec=self._timeout_sec,
        )

        last_usage = TokenUsage()
        emitted_text = False

        def _handle_chunk(chunk: Any) -> str | None:
            nonlocal last_usage
            raw_usage = getattr(chunk, "usage", None) or getattr(
                getattr(chunk, "x_groq", None), "usage", None
            )
            if raw_usage is not None:
                last_usage = _extract_groq_usage(raw_usage, target_model, self._usd_to_inr_rate)

            choices = getattr(chunk, "choices", None) or []
            if not choices:
                return None
            delta_obj = getattr(choices[0], "delta", None)
            content = getattr(delta_obj, "content", None) or ""
            return content if content else None

        if first_chunk is not None:
            delta = _handle_chunk(first_chunk)
            if delta:
                emitted_text = True
                yield StreamEvent(type="text", delta=delta)

        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        anext(stream_iter),
                        timeout=self._timeout_sec,
                    )
                except StopAsyncIteration:
                    break

                delta = _handle_chunk(chunk)
                if delta:
                    emitted_text = True
                    yield StreamEvent(type="text", delta=delta)
        except Exception as exc:
            translated = _translate_groq_error(exc)
            if not emitted_text:
                raise translated from exc
            logger.warning("Groq stream interrupted mid-response: %s", translated)
            yield StreamEvent(type="error", error=str(translated))
            return

        yield StreamEvent(type="usage", usage=last_usage)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError("Groq does not support embeddings")
