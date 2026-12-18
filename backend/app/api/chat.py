from collections.abc import AsyncIterator
from datetime import datetime, timezone
import json
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import StreamingResponse
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING
from qdrant_client import AsyncQdrantClient

from app.config import Settings
from app.core.chat.pipeline import stream_chat_reply
from app.core.llm.base import ChatMessage, LLMProvider, LLMProviderError
from app.deps import (
    enforce_chat_rate_limit,
    get_app_settings,
    get_current_user,
    get_db,
    get_embedder,
    get_llm,
    get_qdrant,
)

router = APIRouter(prefix="/chat", tags=["chat"])


class ChatSendRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    conversation_id: str | None = None


class MessageFeedbackRequest(BaseModel):
    rating: Literal["up", "down"]
    comment: str = Field(default="", max_length=1000)


async def _require_owned_conversation(
    db: AsyncIOMotorDatabase,
    conversation_id: str,
    user_id: str,
) -> dict[str, Any]:
    if not ObjectId.is_valid(conversation_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid conversation_id.",
        )
    conv = await db["conversations"].find_one({"_id": ObjectId(conversation_id)})
    if conv is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )
    if conv.get("user_id") != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this conversation.",
        )
    return conv


def _serialize_conversation(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "user_id": doc["user_id"],
        "title": doc.get("title", "New Conversation"),
        "created_at": doc["created_at"],
        "updated_at": doc["updated_at"],
    }


def _serialize_message(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "conversation_id": doc["conversation_id"],
        "role": doc["role"],
        "content": doc.get("content", ""),
        "citations": doc.get("citations", []),
        "tools_used": doc.get("tools_used", []),
        "abstained": bool(doc.get("abstained", False)),
        "feedback": doc.get("feedback"),
        "created_at": doc["created_at"],
    }


@router.post("/send", dependencies=[Depends(enforce_chat_rate_limit)])
async def chat_send(
    payload: ChatSendRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    llm: LLMProvider = Depends(get_llm),
    embedder: LLMProvider = Depends(get_embedder),
    settings: Settings = Depends(get_app_settings),
) -> StreamingResponse:
    """Stream an NDJSON chat response grounded in the knowledge base and tools."""
    cleaned_msg = payload.message.strip()
    if not cleaned_msg:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Message cannot be blank.",
        )

    if payload.conversation_id is not None:
        await _require_owned_conversation(db, payload.conversation_id, current_user["id"])

    async def _ndjson_stream() -> AsyncIterator[bytes]:
        async for event in stream_chat_reply(
            user_id=current_user["id"],
            conversation_id=payload.conversation_id,
            user_message=cleaned_msg,
            db=db,
            qdrant=qdrant,
            llm_provider=llm,
            embedding_provider=embedder,
            settings=settings,
        ):
            yield (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")

    return StreamingResponse(
        _ndjson_stream(),
        media_type="application/x-ndjson",
        headers={
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-cache",
        },
    )


@router.get("/sessions")
async def list_sessions(
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> list[dict[str, Any]]:
    """List the current user's conversations sorted newest first."""
    docs = (
        await db["conversations"]
        .find({"user_id": current_user["id"]})
        .sort("updated_at", DESCENDING)
        .to_list(length=100)
    )
    return [_serialize_conversation(doc) for doc in docs]


@router.get("/sessions/{conversation_id}")
async def get_session(
    conversation_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Fetch a conversation and its full message history (ownership-enforced)."""
    conv = await _require_owned_conversation(db, conversation_id, current_user["id"])
    msgs = (
        await db["messages"]
        .find({"conversation_id": conversation_id})
        .sort("created_at", ASCENDING)
        .to_list(length=500)
    )
    return {
        "conversation": _serialize_conversation(conv),
        "messages": [_serialize_message(m) for m in msgs],
    }


@router.delete("/sessions/{conversation_id}")
async def delete_session(
    conversation_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, str]:
    """Delete an owned conversation and all of its messages."""
    await _require_owned_conversation(db, conversation_id, current_user["id"])
    await db["messages"].delete_many({"conversation_id": conversation_id})
    await db["conversations"].delete_one({"_id": ObjectId(conversation_id)})
    return {"status": "deleted", "conversation_id": conversation_id}


@router.post("/sessions/{conversation_id}/title")
async def generate_session_title(
    conversation_id: str,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
    llm: LLMProvider = Depends(get_llm),
) -> dict[str, str]:
    """Generate a concise 3-5 word title from the conversation's first user message."""
    conv = await _require_owned_conversation(db, conversation_id, current_user["id"])
    msgs = (
        await db["messages"]
        .find({"conversation_id": conversation_id, "role": "user"})
        .sort("created_at", ASCENDING)
        .to_list(length=1)
    )
    if not msgs:
        return {"id": conversation_id, "title": conv.get("title", "New Conversation")}

    first_text = str(msgs[0].get("content") or "").strip()
    fallback_title = " ".join(first_text.split()[:5]) or "New Conversation"

    title = fallback_title
    try:
        resp = await llm.generate(
            system=(
                "Generate a concise 3 to 5 word title summarizing this user question. "
                "Return ONLY the title with no quotes or trailing punctuation."
            ),
            messages=[ChatMessage(role="user", content=first_text)],
            temperature=0.2,
        )
        candidate = resp.text.strip().strip('"').strip("'").rstrip(".")
        if candidate:
            title = " ".join(candidate.split()[:6])[:80]
    except LLMProviderError:
        title = fallback_title

    await db["conversations"].update_one(
        {"_id": ObjectId(conversation_id)},
        {"$set": {"title": title, "updated_at": datetime.now(timezone.utc)}},
    )
    return {"id": conversation_id, "title": title}


@router.post("/messages/{message_id}/feedback")
async def submit_message_feedback(
    message_id: str,
    payload: MessageFeedbackRequest,
    current_user: dict[str, Any] = Depends(get_current_user),
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Record thumbs up/down feedback on an assistant message owned by current user."""
    if not ObjectId.is_valid(message_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid message_id.")

    msg = await db["messages"].find_one({"_id": ObjectId(message_id)})
    if msg is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found.")

    await _require_owned_conversation(db, msg["conversation_id"], current_user["id"])

    feedback_doc = {
        "rating": payload.rating,
        "comment": payload.comment.strip(),
        "updated_at": datetime.now(timezone.utc),
    }
    await db["messages"].update_one(
        {"_id": ObjectId(message_id)},
        {"$set": {"feedback": feedback_doc}},
    )
    return {"status": "ok", "message_id": message_id, "feedback": feedback_doc}
