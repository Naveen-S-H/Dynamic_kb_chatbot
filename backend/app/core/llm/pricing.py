from datetime import datetime, timezone
import logging

from motor.motor_asyncio import AsyncIOMotorDatabase

logger = logging.getLogger(__name__)

# USD per 1,000,000 tokens: (input_rate, output_rate)
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-embedding-001": (0.15, 0.00),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "fake-llm": (0.0, 0.0),
}


def compute_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Compute estimated USD cost from a model's per-1M token pricing."""
    normalized = model.removeprefix("models/").strip()
    rates = MODEL_PRICING_PER_1M.get(normalized)
    if rates is None:
        logger.warning("No pricing entry for model '%s'; defaulting cost to 0.0", model)
        return 0.0

    input_rate, output_rate = rates
    safe_in = max(0, input_tokens)
    safe_out = max(0, output_tokens)
    cost = (safe_in / 1_000_000) * input_rate + (safe_out / 1_000_000) * output_rate
    return round(cost, 8)


def compute_cost_inr(cost_usd: float, usd_to_inr_rate: float = 85.0) -> float:
    """Convert a USD cost into INR using the configured exchange rate."""
    if usd_to_inr_rate <= 0:
        raise ValueError("usd_to_inr_rate must be positive.")
    return round(max(0.0, cost_usd) * usd_to_inr_rate, 8)


async def log_usage(
    db: AsyncIOMotorDatabase,
    *,
    user_id: str | None,
    conversation_id: str | None,
    provider: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    cost_inr: float = 0.0,
    latency_ms: int,
) -> None:
    """Persist an LLM usage record to MongoDB `usage_logs`."""
    await db["usage_logs"].insert_one(
        {
            "user_id": user_id,
            "conversation_id": conversation_id,
            "provider": provider,
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "cost_inr": cost_inr,
            "latency_ms": latency_ms,
            "created_at": datetime.now(timezone.utc),
        }
    )
