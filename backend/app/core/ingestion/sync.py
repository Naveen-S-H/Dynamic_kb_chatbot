import asyncio
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
from typing import Any
import uuid

from bson import ObjectId
from fastapi import FastAPI
import httpx
from motor.motor_asyncio import AsyncIOMotorDatabase
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue, PointStruct

from app.config import Settings
from app.core.ingestion.chunker import chunk_markdown
from app.core.ingestion.extractor import (
    compute_content_hash,
    extract_html_to_markdown,
    extract_pdf_to_markdown,
    extract_plain_text,
)
from app.core.ingestion.fetcher import (
    FetchedPage,
    crawl_website,
    discover_sitemap_urls,
    fetch_single_url,
)
from app.core.llm.base import LLMProvider
from app.core.llm.factory import get_embedding_provider

logger = logging.getLogger(__name__)


def deterministic_point_id(
    source_id: str,
    url: str,
    chunk_index: int,
    content_hash: str,
) -> str:
    """Generate a deterministic UUIDv5 string for a Qdrant chunk point."""
    raw_key = f"{source_id}|{url}|{chunk_index}|{content_hash}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, raw_key))


async def delete_qdrant_by_field(
    qdrant: AsyncQdrantClient,
    collection: str,
    *,
    field: str,
    value: str,
) -> None:
    """Delete all Qdrant points matching `field == value`."""
    await qdrant.delete(
        collection_name=collection,
        points_selector=FilterSelector(
            filter=Filter(
                must=[FieldCondition(key=field, match=MatchValue(value=value))],
            )
        ),
    )


async def _delete_stale_document_points(
    qdrant: AsyncQdrantClient,
    collection: str,
    *,
    document_id: str,
    keep_content_hash: str,
) -> None:
    """Remove older vectors for `document_id` whose `content_hash` is obsolete."""
    await qdrant.delete(
        collection_name=collection,
        points_selector=FilterSelector(
            filter=Filter(
                must=[FieldCondition(key="document_id", match=MatchValue(value=document_id))],
                must_not=[
                    FieldCondition(key="content_hash", match=MatchValue(value=keep_content_hash))
                ],
            )
        ),
    )


async def _embed_in_batches(
    embedding_provider: LLMProvider,
    texts: list[str],
    batch_size: int,
) -> list[list[float]]:
    vectors: list[list[float]] = []
    for offset in range(0, len(texts), batch_size):
        batch = texts[offset : offset + batch_size]
        vectors.extend(await embedding_provider.embed(batch))
    return vectors


async def _extract_page_content(page: FetchedPage) -> tuple[str, str]:
    is_pdf = page.content_type == "application/pdf" or page.url.lower().endswith(".pdf")
    if is_pdf:
        extracted = await extract_pdf_to_markdown(page.content, fallback_title=page.url)
    else:
        extracted = await extract_html_to_markdown(page.content, page.url)
    return extracted.title, extracted.markdown


async def _collect_source_items(
    source: dict[str, Any],
    settings: Settings,
    http_client: httpx.AsyncClient | None,
) -> list[tuple[str, str, str, bool]]:
    """Return list of `(doc_url, title, markdown, is_deleted)` for a source."""
    source_id = str(source["_id"])
    source_type = source["type"]

    if source_type == "text":
        extracted = extract_plain_text(
            source.get("raw_text", ""),
            title=source.get("name", "Text Document"),
        )
        return [(f"text://{source_id}", extracted.title, extracted.markdown, False)]

    if source_type == "pdf":
        file_path = Path(source["file_path"])
        pdf_bytes = await asyncio.to_thread(file_path.read_bytes)
        extracted = await extract_pdf_to_markdown(
            pdf_bytes,
            fallback_title=source.get("name", file_path.name),
        )
        if not extracted.markdown.strip():
            raise ValueError(
                "No extractable text found in PDF (scanned/image-only PDFs require OCR)."
            )
        return [(f"pdf://{source_id}/{file_path.name}", extracted.title, extracted.markdown, False)]

    if source_type == "url":
        target_url = source["url"]
        if source.get("crawl", False):
            pages = await crawl_website(target_url, settings, client=http_client)
        else:
            pages = [await fetch_single_url(target_url, settings, client=http_client)]

        items: list[tuple[str, str, str, bool]] = []
        for page in pages:
            if page.is_not_found:
                items.append((page.url, page.url, "", True))
                continue
            title, markdown = await _extract_page_content(page)
            items.append((page.url, title, markdown, False))
        return items

    if source_type == "sitemap":
        urls = await discover_sitemap_urls(source["url"], settings, client=http_client)
        items = []
        for idx, page_url in enumerate(urls):
            if idx > 0 and settings.crawl_delay_sec > 0:
                await asyncio.sleep(settings.crawl_delay_sec)
            page = await fetch_single_url(page_url, settings, client=http_client)
            if page.is_not_found:
                items.append((page.url, page.url, "", True))
                continue
            title, markdown = await _extract_page_content(page)
            items.append((page.url, title, markdown, False))
        return items

    raise ValueError(f"Unsupported source type: '{source_type}'")


async def sync_source(
    source_id: str,
    db: AsyncIOMotorDatabase,
    qdrant: AsyncQdrantClient,
    embedding_provider: LLMProvider,
    settings: Settings,
    *,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Idempotently sync a knowledge source into MongoDB documents and Qdrant vectors."""
    if not ObjectId.is_valid(source_id):
        raise ValueError(f"Invalid source_id '{source_id}'")

    source_oid = ObjectId(source_id)
    source = await db["sources"].find_one({"_id": source_oid})
    if source is None:
        raise LookupError(f"Source '{source_id}' not found")

    now = datetime.now(timezone.utc)
    await db["sources"].update_one(
        {"_id": source_oid},
        {"$set": {"status": "processing", "last_error": None, "updated_at": now}},
    )

    stats = {"processed": 0, "skipped": 0, "deleted": 0, "chunks_upserted": 0}

    try:
        items = await _collect_source_items(source, settings, http_client)
        seen_urls: set[str] = set()

        for doc_url, title, markdown, is_deleted in items:
            seen_urls.add(doc_url)
            existing = await db["documents"].find_one({"source_id": source_id, "url": doc_url})

            if is_deleted or not markdown.strip():
                if existing is not None:
                    doc_id = str(existing["_id"])
                    await delete_qdrant_by_field(
                        qdrant,
                        settings.qdrant_collection,
                        field="document_id",
                        value=doc_id,
                    )
                    await db["documents"].update_one(
                        {"_id": existing["_id"]},
                        {
                            "$set": {
                                "status": "deleted",
                                "is_active": False,
                                "chunk_count": 0,
                                "updated_at": datetime.now(timezone.utc),
                            }
                        },
                    )
                    stats["deleted"] += 1
                continue

            new_hash = compute_content_hash(markdown)
            if (
                existing is not None
                and existing.get("content_hash") == new_hash
                and existing.get("status") == "active"
            ):
                stats["skipped"] += 1
                continue

            doc_oid = existing["_id"] if existing is not None else ObjectId()
            doc_id = str(doc_oid)

            chunks = chunk_markdown(
                markdown,
                max_chars=settings.chunk_max_chars,
                overlap_chars=settings.chunk_overlap_chars,
            )
            if not chunks:
                stats["skipped"] += 1
                continue

            vectors = await _embed_in_batches(
                embedding_provider,
                [chunk.text for chunk in chunks],
                settings.embed_batch_size,
            )

            points = [
                PointStruct(
                    id=deterministic_point_id(source_id, doc_url, chunk.chunk_index, new_hash),
                    vector=vector,
                    payload={
                        "is_active": True,
                        "source_id": source_id,
                        "document_id": doc_id,
                        "url": doc_url,
                        "title": title,
                        "heading_path": chunk.heading_path,
                        "chunk_index": chunk.chunk_index,
                        "text": chunk.text,
                        "content_hash": new_hash,
                    },
                )
                for chunk, vector in zip(chunks, vectors, strict=True)
            ]

            # Upsert new vectors BEFORE deleting obsolete ones so search has zero downtime.
            for offset in range(0, len(points), 64):
                await qdrant.upsert(
                    collection_name=settings.qdrant_collection,
                    points=points[offset : offset + 64],
                )
            if existing is not None:
                await _delete_stale_document_points(
                    qdrant,
                    settings.qdrant_collection,
                    document_id=doc_id,
                    keep_content_hash=new_hash,
                )

            doc_now = datetime.now(timezone.utc)
            if existing is None:
                await db["documents"].insert_one(
                    {
                        "_id": doc_oid,
                        "source_id": source_id,
                        "url": doc_url,
                        "title": title,
                        "status": "active",
                        "is_active": True,
                        "content_hash": new_hash,
                        "chunk_count": len(chunks),
                        "created_at": doc_now,
                        "updated_at": doc_now,
                    }
                )
            else:
                await db["documents"].update_one(
                    {"_id": doc_oid},
                    {
                        "$set": {
                            "title": title,
                            "status": "active",
                            "is_active": True,
                            "content_hash": new_hash,
                            "chunk_count": len(chunks),
                            "updated_at": doc_now,
                        }
                    },
                )

            stats["processed"] += 1
            stats["chunks_upserted"] += len(points)

        # For multi-page sitemap/crawl sources, mark previously active documents missing from
        # this sync as deleted and remove their vectors.
        if source["type"] in {"sitemap", "url"} and (
            source["type"] == "sitemap" or source.get("crawl", False)
        ):
            existing_docs = await db["documents"].find(
                {"source_id": source_id, "status": "active"}
            ).to_list(length=None)
            for doc in existing_docs:
                if doc["url"] not in seen_urls:
                    missing_doc_id = str(doc["_id"])
                    await delete_qdrant_by_field(
                        qdrant,
                        settings.qdrant_collection,
                        field="document_id",
                        value=missing_doc_id,
                    )
                    await db["documents"].update_one(
                        {"_id": doc["_id"]},
                        {
                            "$set": {
                                "status": "deleted",
                                "is_active": False,
                                "chunk_count": 0,
                                "updated_at": datetime.now(timezone.utc),
                            }
                        },
                    )
                    stats["deleted"] += 1

        active_doc_count = await db["documents"].count_documents(
            {"source_id": source_id, "status": "active"}
        )
        finished_at = datetime.now(timezone.utc)
        next_sync_at = (
            finished_at + timedelta(minutes=settings.sync_interval_minutes)
            if settings.sync_interval_minutes > 0 and source["type"] in {"url", "sitemap"}
            else None
        )

        await db["sources"].update_one(
            {"_id": source_oid},
            {
                "$set": {
                    "status": "completed",
                    "document_count": active_doc_count,
                    "last_synced_at": finished_at,
                    "next_sync_at": next_sync_at,
                    "last_error": None,
                    "updated_at": finished_at,
                }
            },
        )
        logger.info("Synced source %s: %s", source_id, stats)
        return stats
    except Exception as exc:
        logger.exception("Error syncing source %s", source_id)
        failed_at = datetime.now(timezone.utc)
        await db["sources"].update_one(
            {"_id": source_oid},
            {
                "$set": {
                    "status": "error",
                    "last_error": str(exc) or exc.__class__.__name__,
                    "updated_at": failed_at,
                }
            },
        )
        raise


async def run_source_sync_in_background(
    source_id: str,
    db: AsyncIOMotorDatabase,
    qdrant: AsyncQdrantClient,
    embedding_provider: LLMProvider,
    settings: Settings,
) -> None:
    """Safe FastAPI BackgroundTasks wrapper logging unhandled sync failures."""
    try:
        await sync_source(source_id, db, qdrant, embedding_provider, settings)
    except Exception:
        logger.error("Background sync failed for source %s", source_id, exc_info=True)


async def scheduled_sync_loop(app: FastAPI) -> None:
    """Periodic background loop syncing due URL/sitemap sources when interval > 0."""
    settings: Settings = app.state.settings
    interval_sec = settings.sync_interval_minutes * 60
    if interval_sec <= 0:
        return

    logger.info("Started scheduled KB sync loop (interval=%d min)", settings.sync_interval_minutes)
    try:
        while True:
            await asyncio.sleep(interval_sec)
            db: AsyncIOMotorDatabase = app.state.db
            qdrant: AsyncQdrantClient = app.state.qdrant
            now = datetime.now(timezone.utc)

            due_sources = await db["sources"].find(
                {
                    "type": {"$in": ["url", "sitemap"]},
                    "status": {"$ne": "processing"},
                    "$or": [
                        {"next_sync_at": None},
                        {"next_sync_at": {"$lte": now}},
                    ],
                }
            ).to_list(length=50)

            if not due_sources:
                continue

            embedder = get_embedding_provider(settings)
            for source in due_sources:
                await run_source_sync_in_background(
                    str(source["_id"]),
                    db,
                    qdrant,
                    embedder,
                    settings,
                )
    except asyncio.CancelledError:
        logger.info("Scheduled KB sync loop cancelled cleanly")
        raise
