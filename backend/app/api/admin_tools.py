from datetime import datetime, timezone
import re
from typing import Any, Literal

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, status
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field, model_validator
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError

from app.config import Settings
from app.core.ingestion.ssrf import SSRFError, validate_url_async
from app.core.tools.registry import WebhookParamSpec, execute_webhook
from app.deps import get_app_settings, get_db, require_admin

router = APIRouter(
    prefix="/admin",
    tags=["admin-tools"],
    dependencies=[Depends(require_admin)],
)

_TEMPLATE_TOKEN_RE = re.compile(r"\{[a-zA-Z0-9_]+\}")


class ChatSettingsPayload(BaseModel):
    persona: str = Field(..., min_length=1, max_length=200)
    system_instructions: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=5, gt=0, le=50)
    similarity_threshold: float = Field(default=0.45, ge=0.0, le=1.0)
    fallback_message: str = Field(..., min_length=1, max_length=1000)


class CreateWebhookRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_]+$")
    description: str = Field(default="", max_length=500)
    url: str = Field(..., min_length=1)
    method: Literal["GET", "POST", "PUT", "PATCH"] = "GET"
    parameters: list[WebhookParamSpec] = Field(default_factory=list)
    auth_type: Literal["none", "bearer", "api_key"] = "none"
    auth_header: str = Field(default="X-API-Key", max_length=64)
    auth_token: str = Field(default="", max_length=512)
    response_paths: list[str] = Field(default_factory=list)
    timeout_sec: float = Field(default=10.0, gt=0.0, le=30.0)
    is_active: bool = True


class TestWebhookRequest(BaseModel):
    webhook_id: str | None = None
    webhook: CreateWebhookRequest | None = None
    params: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_target(self) -> "TestWebhookRequest":
        if not self.webhook_id and self.webhook is None:
            raise ValueError("Provide either `webhook_id` or `webhook`.")
        return self


async def _validate_templated_webhook_url(url_template: str) -> None:
    sample_url = _TEMPLATE_TOKEN_RE.sub("sample", url_template.strip())
    await validate_url_async(sample_url)


def _serialize_webhook(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "description": doc.get("description", ""),
        "url": doc["url"],
        "method": doc.get("method", "GET"),
        "parameters": doc.get("parameters", []),
        "auth_type": doc.get("auth_type", "none"),
        "auth_header": doc.get("auth_header", "X-API-Key"),
        "has_auth_token": bool(doc.get("auth_token")),
        "response_paths": doc.get("response_paths", []),
        "timeout_sec": float(doc.get("timeout_sec", 10.0)),
        "is_active": bool(doc.get("is_active", True)),
        "created_at": doc.get("created_at"),
    }


@router.get("/chat-settings")
async def get_chat_settings(
    db: AsyncIOMotorDatabase = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Return active chat persona, instructions, retrieval params, and fallback message."""
    doc = await db["settings"].find_one({"_id": "chat_settings"})
    return {
        "persona": (doc or {}).get("persona") or "a helpful technical documentation assistant",
        "system_instructions": (doc or {}).get("system_instructions")
        or "Be accurate, concise, and transparent when information is unavailable.",
        "top_k": int((doc or {}).get("top_k") or settings.rag_top_k),
        "similarity_threshold": float(
            (doc or {}).get("similarity_threshold")
            if (doc or {}).get("similarity_threshold") is not None
            else settings.similarity_threshold
        ),
        "fallback_message": (doc or {}).get("fallback_message") or settings.fallback_message,
        "updated_at": (doc or {}).get("updated_at"),
    }


@router.put("/chat-settings")
async def update_chat_settings(
    payload: ChatSettingsPayload,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Upsert admin-configured bot persona, instructions, and RAG thresholds."""
    now = datetime.now(timezone.utc)
    update_doc = {
        "persona": payload.persona.strip(),
        "system_instructions": payload.system_instructions.strip(),
        "top_k": payload.top_k,
        "similarity_threshold": payload.similarity_threshold,
        "fallback_message": payload.fallback_message.strip(),
        "updated_at": now,
    }
    await db["settings"].update_one(
        {"_id": "chat_settings"},
        {"$set": update_doc},
        upsert=True,
    )
    return update_doc


@router.get("/webhooks")
async def list_webhooks(
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> list[dict[str, Any]]:
    """List admin-configured webhook tools (auth tokens redacted)."""
    docs = await db["webhooks"].find({}).sort("created_at", DESCENDING).to_list(length=100)
    return [_serialize_webhook(doc) for doc in docs]


@router.post("/webhooks", status_code=status.HTTP_201_CREATED)
async def create_webhook(
    payload: CreateWebhookRequest,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Create a custom REST webhook tool after synchronous SSRF validation."""
    try:
        await _validate_templated_webhook_url(payload.url)
    except SSRFError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    doc = {
        "_id": ObjectId(),
        "name": payload.name,
        "description": payload.description.strip(),
        "url": payload.url.strip(),
        "method": payload.method,
        "parameters": [p.model_dump() for p in payload.parameters],
        "auth_type": payload.auth_type,
        "auth_header": payload.auth_header,
        "auth_token": payload.auth_token,
        "response_paths": payload.response_paths,
        "timeout_sec": payload.timeout_sec,
        "is_active": payload.is_active,
        "created_at": now,
    }
    try:
        await db["webhooks"].insert_one(doc)
    except DuplicateKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Webhook '{payload.name}' already exists.",
        ) from exc

    return _serialize_webhook(doc)


@router.delete("/webhooks/{webhook_id}")
async def delete_webhook(
    webhook_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, str]:
    """Delete an admin-configured webhook tool."""
    if not ObjectId.is_valid(webhook_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid webhook_id.")
    res = await db["webhooks"].delete_one({"_id": ObjectId(webhook_id)})
    if res.deleted_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Webhook not found.")
    return {"status": "deleted", "webhook_id": webhook_id}


@router.post("/webhooks/test")
async def test_webhook(
    payload: TestWebhookRequest,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> dict[str, Any]:
    """Sandbox-test a saved or draft webhook through the SSRF-guarded executor."""
    if payload.webhook_id:
        if not ObjectId.is_valid(payload.webhook_id):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid webhook_id.")
        wh_doc = await db["webhooks"].find_one({"_id": ObjectId(payload.webhook_id)})
        if wh_doc is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Webhook not found.")
    else:
        assert payload.webhook is not None
        wh_doc = payload.webhook.model_dump()

    try:
        result = await execute_webhook(wh_doc, payload.params)
        return {"ok": True, **result}
    except (SSRFError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Webhook execution failed: {exc}",
        ) from exc


@router.get("/leads")
async def list_leads(
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> list[dict[str, Any]]:
    """List captured leads ordered newest first."""
    docs = await db["leads"].find({}).sort("created_at", DESCENDING).to_list(length=200)
    return [
        {
            "id": str(doc["_id"]),
            "user_id": doc.get("user_id"),
            "conversation_id": doc.get("conversation_id"),
            "name": doc.get("name", ""),
            "email": doc.get("email", ""),
            "phone": doc.get("phone", ""),
            "notes": doc.get("notes", ""),
            "created_at": doc.get("created_at"),
        }
        for doc in docs
    ]
