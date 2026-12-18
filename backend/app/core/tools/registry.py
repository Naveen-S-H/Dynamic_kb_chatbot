from datetime import datetime, timezone
import json
import re
from typing import Any, Literal
from urllib.parse import quote

import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, EmailStr, Field, field_validator
from qdrant_client import AsyncQdrantClient

from app.config import Settings
from app.core.ingestion.fetcher import build_safe_http_client
from app.core.ingestion.ssrf import validate_url_async
from app.core.llm.base import LLMProvider
from app.core.retrieval.search import RetrievalResult, retrieve_context

_PATH_TOKEN_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


class LeadInput(BaseModel):
    """Validated user contact lead captured via the chat tool."""

    name: str = Field(..., min_length=1, max_length=120)
    email: EmailStr
    phone: str = Field(default="", max_length=40)
    notes: str = Field(default="", max_length=1000)

    @field_validator("name", "phone", "notes")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        return value.strip()


class WebhookParamSpec(BaseModel):
    """Schema describing one parameter accepted by an admin-configured webhook."""

    name: str = Field(..., min_length=1, max_length=64)
    type: Literal["str", "int", "float", "bool"] = "str"
    location: Literal["query", "path", "body", "header"] = "query"
    required: bool = False
    description: str = ""


class ToolSpec(BaseModel):
    """Uniform tool definition exposed to the agentic chat planner."""

    name: str
    description: str
    parameters: dict[str, str]


def cast_param_value(raw: Any, param_type: Literal["str", "int", "float", "bool"]) -> Any:
    """Cast a dynamic tool argument into the parameter's configured primitive type."""
    if param_type == "str":
        return str(raw)
    if param_type == "int":
        return int(raw)
    if param_type == "float":
        return float(raw)
    if param_type == "bool":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            lowered = raw.strip().lower()
            if lowered in {"true", "1", "yes"}:
                return True
            if lowered in {"false", "0", "no"}:
                return False
        raise ValueError(f"Cannot cast {raw!r} to bool")
    raise ValueError(f"Unsupported parameter type: {param_type}")


def extract_json_path(data: Any, path: str) -> Any:
    """Extract a nested value from JSON data using dot-notation (supports list indices)."""
    current = data
    for segment in path.split("."):
        if not segment:
            continue
        if isinstance(current, dict):
            if segment not in current:
                return None
            current = current[segment]
        elif isinstance(current, list):
            if not segment.isdigit():
                return None
            idx = int(segment)
            if idx < 0 or idx >= len(current):
                return None
            current = current[idx]
        else:
            return None
    return current


def filter_json_by_paths(data: Any, response_paths: list[str]) -> Any:
    """Project a webhook JSON response to only the admin-configured dot-notation paths."""
    cleaned_paths = [p.strip() for p in response_paths if p and p.strip()]
    if not cleaned_paths:
        return data
    return {path: extract_json_path(data, path) for path in cleaned_paths}


def format_retrieval_context(result: RetrievalResult) -> str:
    """Format retrieved chunks as numbered context blocks for LLM grounding."""
    if not result.chunks:
        return ""
    blocks: list[str] = []
    for idx, chunk in enumerate(result.chunks, start=1):
        section = f" > {chunk.heading_path}" if chunk.heading_path else ""
        blocks.append(
            f"[{idx}] {chunk.title}{section} (source: {chunk.url}, score={chunk.score})\n"
            f"{chunk.text}"
        )
    return "\n\n---\n\n".join(blocks)


async def run_search_kb(
    query: str,
    *,
    qdrant: AsyncQdrantClient,
    embedding_provider: LLMProvider,
    settings: Settings,
    top_k: int | None = None,
    similarity_threshold: float | None = None,
) -> RetrievalResult:
    """Execute semantic knowledge-base retrieval."""
    return await retrieve_context(
        query,
        qdrant=qdrant,
        embedding_provider=embedding_provider,
        settings=settings,
        top_k=top_k,
        similarity_threshold=similarity_threshold,
    )


async def run_capture_lead(
    db: AsyncIOMotorDatabase,
    *,
    user_id: str,
    conversation_id: str | None,
    name: str,
    email: str,
    phone: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """Validate and persist a lead document linked to conversation_id and user_id."""
    validated = LeadInput(name=name, email=email, phone=phone, notes=notes)
    doc = {
        "user_id": user_id,
        "conversation_id": conversation_id,
        "name": validated.name,
        "email": validated.email.strip().lower(),
        "phone": validated.phone,
        "notes": validated.notes,
        "created_at": datetime.now(timezone.utc),
    }
    res = await db["leads"].insert_one(doc)
    return {
        "status": "saved",
        "lead_id": str(res.inserted_id),
        "email": doc["email"],
    }


async def execute_webhook(
    webhook_doc: dict[str, Any],
    params: dict[str, Any],
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Execute an admin-defined REST webhook safely behind our Phase 4 SSRF guard."""
    url_template = str(webhook_doc["url"])
    method = str(webhook_doc.get("method", "GET")).upper()
    timeout_sec = float(webhook_doc.get("timeout_sec", 10.0))

    raw_specs = webhook_doc.get("parameters") or []
    specs = [WebhookParamSpec.model_validate(item) for item in raw_specs]

    path_params: dict[str, str] = {}
    query_params: dict[str, Any] = {}
    body_params: dict[str, Any] = {}
    header_params: dict[str, str] = {}

    for spec in specs:
        if spec.name not in params or params[spec.name] is None:
            if spec.required:
                raise ValueError(f"Missing required webhook parameter '{spec.name}'.")
            continue

        casted = cast_param_value(params[spec.name], spec.type)
        if spec.location == "path":
            path_params[spec.name] = quote(str(casted), safe="")
        elif spec.location == "query":
            query_params[spec.name] = casted
        elif spec.location == "body":
            body_params[spec.name] = casted
        elif spec.location == "header":
            header_params[spec.name] = str(casted)

    def _replace_path_token(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in path_params:
            raise ValueError(f"Missing path parameter '{{{key}}}' in webhook URL.")
        return path_params[key]

    resolved_url = _PATH_TOKEN_RE.sub(_replace_path_token, url_template)

    # Mandatory Phase 4 SSRF check on final URL before every request.
    await validate_url_async(resolved_url)

    auth_type = str(webhook_doc.get("auth_type", "none")).lower()
    auth_token = str(webhook_doc.get("auth_token") or "")
    auth_header = str(webhook_doc.get("auth_header") or "X-API-Key")
    if auth_type == "bearer" and auth_token:
        header_params["Authorization"] = f"Bearer {auth_token}"
    elif auth_type == "api_key" and auth_token:
        header_params[auth_header] = auth_token

    async def _send(active_client: httpx.AsyncClient) -> httpx.Response:
        request_kwargs: dict[str, Any] = {
            "method": method,
            "url": resolved_url,
            "params": query_params or None,
            "headers": header_params or None,
        }
        if method in {"POST", "PUT", "PATCH"} and body_params:
            request_kwargs["json"] = body_params
        return await active_client.request(**request_kwargs)

    if client is not None:
        resp = await _send(client)
    else:
        async with build_safe_http_client(timeout_sec=timeout_sec) as managed_client:
            resp = await _send(managed_client)

    resp.raise_for_status()

    content_type = resp.headers.get("content-type", "").lower()
    if "json" in content_type or resp.text.lstrip().startswith(("{", "[")):
        try:
            parsed: Any = resp.json()
            filtered = filter_json_by_paths(parsed, webhook_doc.get("response_paths") or [])
        except json.JSONDecodeError:
            filtered = resp.text[:4000]
    else:
        filtered = resp.text[:4000]

    return {
        "status_code": resp.status_code,
        "data": filtered,
    }


def build_tool_catalog(webhooks: list[dict[str, Any]]) -> list[ToolSpec]:
    """Assemble built-in tools plus active admin-configured webhooks."""
    catalog: list[ToolSpec] = [
        ToolSpec(
            name="search_kb",
            description="Search the company/product documentation knowledge base for verified facts.",
            parameters={"query": "Standalone search query string"},
        ),
        ToolSpec(
            name="capture_lead",
            description=(
                "Save a user's contact request/lead when they provide their name and email "
                "for human follow-up."
            ),
            parameters={
                "name": "Full name (required)",
                "email": "Email address (required)",
                "phone": "Optional phone number",
                "notes": "Optional summary of the user's question or request",
            },
        ),
    ]

    for wh in webhooks:
        if not wh.get("is_active", True):
            continue
        param_desc = {
            p["name"]: f"{p.get('type', 'str')} ({'required' if p.get('required') else 'optional'}): {p.get('description', '')}".strip()
            for p in (wh.get("parameters") or [])
        }
        catalog.append(
            ToolSpec(
                name=wh["name"],
                description=wh.get("description") or f"Execute webhook {wh['name']}",
                parameters=param_desc,
            )
        )

    return catalog
