from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.deps import get_db, require_admin

router = APIRouter(
    prefix="/admin",
    tags=["admin-analytics"],
    dependencies=[Depends(require_admin)],
)


@router.get("/analytics")
async def get_analytics_summary(
    days: int = Query(default=7, ge=1, le=365),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Aggregate conversation, message, lead, token, cost, and latency metrics."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    time_filter = {"created_at": {"$gte": since}}

    total_conversations = await db["conversations"].count_documents(time_filter)
    total_messages = await db["messages"].count_documents(time_filter)
    total_leads = await db["leads"].count_documents(time_filter)

    usage_pipeline = [
        {"$match": time_filter},
        {
            "$group": {
                "_id": None,
                "total_input_tokens": {"$sum": "$input_tokens"},
                "total_output_tokens": {"$sum": "$output_tokens"},
                "total_cost_usd": {"$sum": "$cost_usd"},
                "total_cost_inr": {"$sum": "$cost_inr"},
                "avg_latency_ms": {"$avg": "$latency_ms"},
            }
        },
    ]
    agg_rows = await db["usage_logs"].aggregate(usage_pipeline).to_list(length=1)
    usage_row = agg_rows[0] if agg_rows else {}

    return {
        "days": days,
        "since": since.isoformat(),
        "total_conversations": int(total_conversations),
        "total_messages": int(total_messages),
        "total_leads": int(total_leads),
        "total_input_tokens": int(usage_row.get("total_input_tokens") or 0),
        "total_output_tokens": int(usage_row.get("total_output_tokens") or 0),
        "total_cost_usd": round(float(usage_row.get("total_cost_usd") or 0.0), 8),
        "total_cost_inr": round(float(usage_row.get("total_cost_inr") or 0.0), 8),
        "avg_latency_ms": round(float(usage_row.get("avg_latency_ms") or 0.0), 2),
    }
