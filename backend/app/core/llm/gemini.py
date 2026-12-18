import asyncio
from collections.abc import AsyncIterator
import logging
import time

from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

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
    validate_embedding_dimensions,
)
from app.core.llm.pricing import compute_cost_inr, compute_cost_usd

logger = logging.getLogger(__name__)

_GEMINI_EMBED_BATCH_SIZE = 100


def _translate_genai_error(exc: Exception) -> LLMProviderError:
    """Map Google GenAI SDK errors into normalized transient vs permanent errors."""
    if isinstance(exc, LLMProviderError):
        return exc
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        if code == 429 or (isinstance(code, int) and code >= 500):
            return LLMTransientError(f"Gemini transient API error (status={code}): {exc}")
        return LLMProviderError(f"Gemini API error (status={code}): {exc}", transient=False)
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, ConnectionError)):
        return LLMTransientError(f"Gemini network/timeout error: {exc}")
    return LLMProviderError(f"Gemini unexpected error: {exc}", transient=False)


def _to_gemini_contents(
    system: str,
    messages: list[ChatMessage],
) -> tuple[str | None, list[genai_types.Content]]:
    """Normalize ChatMessages into Gemini Content objects (`assistant` -> `model`)."""
    system_parts: list[str] = [system.strip()] if system and system.strip() else []
    contents: list[genai_types.Content] = []

    for msg in messages:
        if msg.role == "system":
            if msg.content.strip():
                system_parts.append(msg.content.strip())
            continue

        gemini_role = "model" if msg.role == "assistant" else "user"
        contents.append(
            genai_types.Content(
                role=gemini_role,
                parts=[genai_types.Part.from_text(text=msg.content)],
            )
        )

    if not contents:
        raise LLMProviderError("At least one user or assistant message is required.")

    merged_system = "\n\n".join(system_parts) if system_parts else None
    return merged_system, contents


def _extract_gemini_usage(
    response: object,
    model: str,
    usd_to_inr_rate: float,
) -> TokenUsage:
    meta = getattr(response, "usage_metadata", None)
    input_tokens = int(getattr(meta, "prompt_token_count", 0) or 0)
    output_tokens = int(getattr(meta, "candidates_token_count", 0) or 0)
    cost_usd = compute_cost_usd(model, input_tokens, output_tokens)
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        cost_inr=compute_cost_inr(cost_usd, usd_to_inr_rate),
    )


class GeminiProvider(LLMProvider):
    """Google Gemini adapter for text generation, streaming, and embeddings."""

    provider_name = "gemini"

    def __init__(
        self,
        settings: Settings,
        client: genai.Client | None = None,
    ) -> None:
        self._settings = settings
        self._default_model = settings.gemini_model
        self._embedding_model = settings.embedding_model
        self._embedding_dim = settings.embedding_dim
        self._timeout_sec = settings.llm_timeout_sec
        self._max_retries = settings.llm_max_retries
        self._usd_to_inr_rate = settings.usd_to_inr_rate
        self._client = client or genai.Client(api_key=settings.google_api_key)

    async def generate(
        self,
        system: str,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float = 0.2,
    ) -> LLMResponse:
        target_model = model or self._default_model
        system_instruction, contents = _to_gemini_contents(system, messages)
        config = genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
        )

        start = time.perf_counter()

        async def _call() -> genai_types.GenerateContentResponse:
            try:
                return await self._client.aio.models.generate_content(
                    model=target_model,
                    contents=contents,
                    config=config,
                )
            except Exception as exc:
                raise _translate_genai_error(exc) from exc

        response = await retry_transient_async(
            _call,
            max_retries=self._max_retries,
            timeout_sec=self._timeout_sec,
        )
        text = getattr(response, "text", None) or ""
        usage = _extract_gemini_usage(response, target_model, self._usd_to_inr_rate)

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
        system_instruction, contents = _to_gemini_contents(system, messages)
        config = genai_types.GenerateContentConfig(
            system_instruction=system_instruction,
            temperature=temperature,
        )

        async def _open_and_prime() -> tuple[AsyncIterator[genai_types.GenerateContentResponse], object | None]:
            try:
                iterator = await self._client.aio.models.generate_content_stream(
                    model=target_model,
                    contents=contents,
                    config=config,
                )
                first_chunk = await anext(iterator, None)
                return iterator, first_chunk
            except Exception as exc:
                raise _translate_genai_error(exc) from exc

        # Retry opening + priming ONLY before any token has been yielded downstream.
        stream_iter, first_chunk = await retry_transient_async(
            _open_and_prime,
            max_retries=self._max_retries,
            timeout_sec=self._timeout_sec,
        )

        last_usage = TokenUsage()
        emitted_text = False

        def _handle_chunk(chunk: object) -> str | None:
            nonlocal last_usage
            if getattr(chunk, "usage_metadata", None) is not None:
                last_usage = _extract_gemini_usage(chunk, target_model, self._usd_to_inr_rate)
            chunk_text = getattr(chunk, "text", None) or ""
            return chunk_text if chunk_text else None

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
            translated = _translate_genai_error(exc)
            if not emitted_text:
                raise translated from exc
            logger.warning("Gemini stream interrupted mid-response: %s", translated)
            yield StreamEvent(type="error", error=str(translated))
            return

        yield StreamEvent(type="usage", usage=last_usage)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        config = genai_types.EmbedContentConfig(
            output_dimensionality=self._embedding_dim,
        )
        all_vectors: list[list[float]] = []

        for offset in range(0, len(texts), _GEMINI_EMBED_BATCH_SIZE):
            batch = texts[offset : offset + _GEMINI_EMBED_BATCH_SIZE]

            async def _embed_batch(chunk: list[str] = batch) -> genai_types.EmbedContentResponse:
                try:
                    return await self._client.aio.models.embed_content(
                        model=self._embedding_model,
                        contents=chunk,
                        config=config,
                    )
                except Exception as exc:
                    raise _translate_genai_error(exc) from exc

            response = await retry_transient_async(
                _embed_batch,
                max_retries=self._max_retries,
                timeout_sec=self._timeout_sec,
            )

            embeddings = getattr(response, "embeddings", None) or []
            if len(embeddings) != len(batch):
                raise LLMProviderError(
                    f"Gemini returned {len(embeddings)} embeddings for batch of {len(batch)} texts."
                )
            for item in embeddings:
                all_vectors.append(list(item.values))

        return validate_embedding_dimensions(
            all_vectors,
            expected_dim=self._embedding_dim,
            provider=self.provider_name,
        )
