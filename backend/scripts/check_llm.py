import asyncio
import sys

from app.config import get_settings
from app.core.llm.base import ChatMessage, LLMProviderError
from app.core.llm.factory import get_embedding_provider, get_llm_provider


async def run_check() -> int:
    settings = get_settings()
    if settings.google_api_key == "your-google-api-key-here":
        print(
            "ERROR: GOOGLE_API_KEY in .env is still the placeholder value. "
            "Set a real Gemini API key in .env and re-run `python -m scripts.check_llm`."
        )
        return 1

    llm = get_llm_provider("gemini", settings)
    embedder = get_embedding_provider(settings)

    print(f"Streaming from {llm.provider_name} ({settings.gemini_model}):")
    final_usage = None
    try:
        async for event in llm.stream(
            system="You are a concise engineering assistant.",
            messages=[
                ChatMessage(
                    role="user",
                    content="In one short sentence, why do vector databases use cosine similarity?",
                )
            ],
        ):
            if event.type == "text":
                print(event.delta, end="", flush=True)
            elif event.type == "usage":
                final_usage = event.usage
            elif event.type == "error":
                print(f"\nStream error: {event.error}")
                return 1
        print()

        vectors = await embedder.embed(["hello"])
        print(f"Embedding length ({settings.embedding_model}): {len(vectors[0])}")
        if final_usage is not None:
            print(
                f"Usage: input={final_usage.input_tokens} tokens, "
                f"output={final_usage.output_tokens} tokens, "
                f"cost_usd=${final_usage.cost_usd:.8f}, "
                f"cost_inr=INR {final_usage.cost_inr:.6f}"
            )
    except LLMProviderError as exc:
        print(f"\nLLM check failed: {exc}")
        return 1

    return 0


def main() -> None:
    raise SystemExit(asyncio.run(run_check()))


if __name__ == "__main__":
    main()
