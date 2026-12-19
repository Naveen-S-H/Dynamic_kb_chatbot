import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from typing import Any, Literal
import uuid

from bson import ObjectId
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel, Field, ValidationError, model_validator
from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue, PointIdsList, PointStruct

from app.config import PROJECT_ROOT, Settings
from app.core.ingestion.extractor import compute_content_hash
from app.core.ingestion.ssrf import SSRFError, validate_url_async
from app.core.ingestion.sync import delete_qdrant_by_field, run_source_sync_in_background
from app.core.llm.base import LLMProvider
from app.deps import get_app_settings, get_db, get_embedder, get_qdrant, require_admin

router = APIRouter(
    prefix="/admin",
    tags=["admin-sources"],
    dependencies=[Depends(require_admin)],
)


class CreateSourceRequest(BaseModel):
    type: Literal["url", "sitemap", "text"]
    name: str = Field(..., min_length=1, max_length=120)
    url: str | None = None
    raw_text: str | None = None
    crawl: bool = False

    @model_validator(mode="after")
    def _validate_payload(self) -> "CreateSourceRequest":
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Source name cannot be blank.")
        if self.type in {"url", "sitemap"} and not (self.url and self.url.strip()):
            raise ValueError("`url` is required for url and sitemap sources.")
        if self.type == "text" and not (self.raw_text and self.raw_text.strip()):
            raise ValueError("`raw_text` is required for text sources.")
        return self


class PatchChunkRequest(BaseModel):
    text: str | None = Field(default=None, min_length=1)
    is_active: bool | None = None

    @model_validator(mode="after")
    def _validate_at_least_one(self) -> "PatchChunkRequest":
        if self.text is None and self.is_active is None:
            raise ValueError("Provide at least one of `text` or `is_active`.")
        if self.text is not None:
            cleaned = self.text.strip()
            if not cleaned:
                raise ValueError("Chunk `text` cannot be blank.")
            self.text = cleaned
        return self


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "source"
    return f"{base}-{uuid.uuid4().hex[:6]}"


def _serialize_source(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "name": doc["name"],
        "slug": doc["slug"],
        "type": doc["type"],
        "url": doc.get("url"),
        "crawl": bool(doc.get("crawl", False)),
        "status": doc.get("status", "pending"),
        "document_count": int(doc.get("document_count", 0)),
        "last_synced_at": doc.get("last_synced_at"),
        "last_error": doc.get("last_error"),
        "created_at": doc["created_at"],
    }


def _serialize_document(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "source_id": doc["source_id"],
        "url": doc["url"],
        "title": doc.get("title", ""),
        "status": doc.get("status", "active"),
        "is_active": bool(doc.get("is_active", True)),
        "content_hash": doc.get("content_hash", ""),
        "chunk_count": int(doc.get("chunk_count", 0)),
        "updated_at": doc.get("updated_at"),
    }


def _require_valid_object_id(raw_id: str, label: str = "id") -> ObjectId:
    if not ObjectId.is_valid(raw_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {label}: '{raw_id}'.",
        )
    return ObjectId(raw_id)


@router.post("/sources", status_code=status.HTTP_201_CREATED)
async def create_source(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db),
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    embedder: LLMProvider = Depends(get_embedder),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Create a url, sitemap, text, or multipart PDF knowledge source and queue sync."""
    content_type = request.headers.get("content-type", "").lower()
    source_oid = ObjectId()
    source_id = str(source_oid)
    now = datetime.now(timezone.utc)

    source_doc: dict[str, Any]
    if content_type.startswith("multipart/form-data"):
        form = await request.form()
        source_type = str(form.get("type", "pdf")).strip().lower()
        name = str(form.get("name", "")).strip()
        if source_type != "pdf":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Multipart upload is supported for `type=pdf`.",
            )
        if not name:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="`name` is required.",
            )

        uploaded = form.get("file")
        if not isinstance(uploaded, UploadFile) and not hasattr(uploaded, "read"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="`file` upload is required for PDF sources.",
            )

        pdf_bytes = await uploaded.read()  # type: ignore[union-attr]
        max_bytes = settings.max_file_size_mb * 1024 * 1024
        if not pdf_bytes or len(pdf_bytes) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"PDF file must be non-empty and <= {settings.max_file_size_mb} MB.",
            )
        if b"%PDF-" not in pdf_bytes[:1024]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Uploaded file is not a valid PDF.",
            )

        storage_root = Path(settings.local_storage_dir)
        if not storage_root.is_absolute():
            storage_root = PROJECT_ROOT / storage_root
        upload_dir = storage_root / "uploads"
        upload_dir.mkdir(parents=True, exist_ok=True)
        safe_filename = Path(getattr(uploaded, "filename", None) or f"{source_id}.pdf").name
        file_path = upload_dir / f"{source_id}_{safe_filename}"
        await asyncio.to_thread(file_path.write_bytes, pdf_bytes)

        source_doc = {
            "_id": source_oid,
            "name": name,
            "slug": _slugify(name),
            "type": "pdf",
            "file_path": str(file_path),
            "status": "pending",
            "document_count": 0,
            "last_synced_at": None,
            "next_sync_at": None,
            "last_error": None,
            "created_at": now,
            "updated_at": now,
        }
    else:
        try:
            raw_json = await request.json()
            parsed = CreateSourceRequest.model_validate(raw_json)
        except (json.JSONDecodeError, ValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from exc

        validated_url: str | None = None
        if parsed.type in {"url", "sitemap"}:
            assert parsed.url is not None
            try:
                validated_url = await validate_url_async(parsed.url)
            except SSRFError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=str(exc),
                ) from exc

        source_doc = {
            "_id": source_oid,
            "name": parsed.name,
            "slug": _slugify(parsed.name),
            "type": parsed.type,
            "url": validated_url,
            "raw_text": parsed.raw_text.strip() if parsed.raw_text else None,
            "crawl": parsed.crawl,
            "status": "pending",
            "document_count": 0,
            "last_synced_at": None,
            "next_sync_at": None,
            "last_error": None,
            "created_at": now,
            "updated_at": now,
        }

    try:
        await db["sources"].insert_one(source_doc)
    except DuplicateKeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A source with this slug already exists.",
        ) from exc

    background_tasks.add_task(
        run_source_sync_in_background,
        source_id,
        db,
        qdrant,
        embedder,
        settings,
    )
    return _serialize_source(source_doc)


@router.get("/sources")
async def list_sources(
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> list[dict[str, Any]]:
    """List all knowledge sources ordered by most recently created."""
    docs = await db["sources"].find({}).sort("created_at", DESCENDING).to_list(length=200)
    return [_serialize_source(doc) for doc in docs]


@router.post("/sources/{source_id}/sync", status_code=status.HTTP_202_ACCEPTED)
async def trigger_source_sync(
    source_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncIOMotorDatabase = Depends(get_db),
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    embedder: LLMProvider = Depends(get_embedder),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    """Queue a manual background re-sync for an existing source."""
    source_oid = _require_valid_object_id(source_id, "source_id")
    source = await db["sources"].find_one({"_id": source_oid})
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found.")

    if source["type"] in {"url", "sitemap"} and source.get("url"):
        try:
            await validate_url_async(source["url"])
        except SSRFError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    background_tasks.add_task(
        run_source_sync_in_background,
        source_id,
        db,
        qdrant,
        embedder,
        settings,
    )
    return {"status": "queued", "source_id": source_id}


@router.delete("/sources/{source_id}")
async def delete_source(
    source_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    """Delete a source, its MongoDB documents, local upload (if any), and Qdrant vectors."""
    source_oid = _require_valid_object_id(source_id, "source_id")
    source = await db["sources"].find_one({"_id": source_oid})
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found.")

    await delete_qdrant_by_field(
        qdrant,
        settings.qdrant_collection,
        field="source_id",
        value=source_id,
    )
    await db["documents"].delete_many({"source_id": source_id})
    await db["sources"].delete_one({"_id": source_oid})

    if source.get("file_path"):
        file_path = Path(source["file_path"])
        if file_path.exists():
            await asyncio.to_thread(file_path.unlink, missing_ok=True)

    return {"status": "deleted", "source_id": source_id}


@router.get("/sources/{source_id}/documents")
async def list_source_documents(
    source_id: str,
    db: AsyncIOMotorDatabase = Depends(get_db),
) -> list[dict[str, Any]]:
    """List ingested/crawled documents belonging to a source."""
    source_oid = _require_valid_object_id(source_id, "source_id")
    if await db["sources"].find_one({"_id": source_oid}) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Source not found.")

    docs = await db["documents"].find({"source_id": source_id}).to_list(length=500)
    return [_serialize_document(doc) for doc in docs]


@router.get("/documents/{document_id}/chunks")
async def list_document_chunks(
    document_id: str,
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    settings: Settings = Depends(get_app_settings),
) -> list[dict[str, Any]]:
    """Fetch stored Qdrant chunks for a document ordered by `chunk_index`."""
    _require_valid_object_id(document_id, "document_id")

    points, _ = await qdrant.scroll(
        collection_name=settings.qdrant_collection,
        scroll_filter=Filter(
            must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))]
        ),
        limit=1000,
        with_payload=True,
        with_vectors=False,
    )

    serialized = [
        {
            "point_id": str(pt.id),
            "chunk_index": int((pt.payload or {}).get("chunk_index", 0)),
            "heading_path": (pt.payload or {}).get("heading_path", ""),
            "text": (pt.payload or {}).get("text", ""),
            "is_active": bool((pt.payload or {}).get("is_active", True)),
            "content_hash": (pt.payload or {}).get("content_hash", ""),
        }
        for pt in points
    ]
    serialized.sort(key=lambda item: item["chunk_index"])
    return serialized


@router.patch("/chunks/{point_id}")
async def patch_chunk(
    point_id: str,
    payload: PatchChunkRequest,
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    embedder: LLMProvider = Depends(get_embedder),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, Any]:
    """Edit chunk text (re-embedding on change) and/or toggle `is_active`."""
    records = await qdrant.retrieve(
        collection_name=settings.qdrant_collection,
        ids=[point_id],
        with_payload=True,
        with_vectors=True,
    )
    if not records:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chunk not found.")

    existing = records[0]
    current_payload = dict(existing.payload or {})

    if payload.is_active is not None:
        current_payload["is_active"] = payload.is_active

    if payload.text is not None:
        new_vector = (await embedder.embed([payload.text]))[0]
        current_payload["text"] = payload.text
        current_payload["content_hash"] = compute_content_hash(payload.text)
        await qdrant.upsert(
            collection_name=settings.qdrant_collection,
            points=[
                PointStruct(
                    id=existing.id,
                    vector=new_vector,
                    payload=current_payload,
                )
            ],
        )
    else:
        await qdrant.set_payload(
            collection_name=settings.qdrant_collection,
            payload={"is_active": current_payload["is_active"]},
            points=[existing.id],
        )

    return {
        "point_id": str(existing.id),
        "chunk_index": int(current_payload.get("chunk_index", 0)),
        "heading_path": current_payload.get("heading_path", ""),
        "text": current_payload.get("text", ""),
        "is_active": bool(current_payload.get("is_active", True)),
        "content_hash": current_payload.get("content_hash", ""),
    }


@router.delete("/chunks/{point_id}")
async def delete_chunk(
    point_id: str,
    qdrant: AsyncQdrantClient = Depends(get_qdrant),
    settings: Settings = Depends(get_app_settings),
) -> dict[str, str]:
    """Delete a single chunk point from Qdrant by point_id."""
    await qdrant.delete(
        collection_name=settings.qdrant_collection,
        points_selector=PointIdsList(points=[point_id]),
    )
    return {"status": "deleted", "point_id": point_id}
