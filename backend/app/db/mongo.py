import logging

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

logger = logging.getLogger(__name__)


async def ensure_mongo_indexes(db: AsyncIOMotorDatabase) -> None:
    """Idempotently create MongoDB indexes required by the application."""
    await db["users"].create_index([("email", ASCENDING)], unique=True, name="uq_users_email")

    await db["sources"].create_index([("slug", ASCENDING)], unique=True, name="uq_sources_slug")
    await db["sources"].create_index([("status", ASCENDING)], name="idx_sources_status")
    await db["sources"].create_index([("next_sync_at", ASCENDING)], name="idx_sources_next_sync_at")
    await db["sources"].create_index([("created_at", DESCENDING)], name="idx_sources_created_at")

    # Drop legacy unique (source_id, content_hash) index if present so duplicate
    # content across distinct URLs under the same source never triggers E11000.
    existing_doc_indexes = await db["documents"].index_information()
    if "uq_documents_source_hash" in existing_doc_indexes:
        await db["documents"].drop_index("uq_documents_source_hash")

    await db["documents"].create_index(
        [("source_id", ASCENDING), ("url", ASCENDING)],
        unique=True,
        name="uq_documents_source_url",
    )
    await db["documents"].create_index(
        [("source_id", ASCENDING), ("is_active", ASCENDING)],
        name="idx_documents_source_active",
    )
    await db["documents"].create_index([("status", ASCENDING)], name="idx_documents_status")
    await db["documents"].create_index(
        [("content_hash", ASCENDING)],
        name="idx_documents_content_hash",
    )

    await db["chunks"].create_index(
        [("document_id", ASCENDING), ("chunk_index", ASCENDING)],
        name="idx_chunks_doc_order",
    )
    await db["chunks"].create_index([("is_active", ASCENDING)], name="idx_chunks_active")

    await db["chat_sessions"].create_index(
        [("updated_at", DESCENDING)],
        name="idx_chat_sessions_updated_at",
    )

    await db["conversations"].create_index(
        [("user_id", ASCENDING), ("updated_at", DESCENDING)],
        name="idx_conversations_user_updated",
    )
    await db["messages"].create_index(
        [("conversation_id", ASCENDING), ("created_at", ASCENDING)],
        name="idx_messages_conv_created",
    )
    await db["leads"].create_index([("created_at", DESCENDING)], name="idx_leads_created_at")
    await db["leads"].create_index([("email", ASCENDING)], name="idx_leads_email")
    await db["webhooks"].create_index([("name", ASCENDING)], unique=True, name="uq_webhooks_name")

    await db["usage_logs"].create_index(
        [("user_id", ASCENDING), ("created_at", DESCENDING)],
        name="idx_usage_logs_user_created",
    )
    await db["usage_logs"].create_index(
        [("conversation_id", ASCENDING), ("created_at", DESCENDING)],
        name="idx_usage_logs_conv_created",
    )
    await db["usage_logs"].create_index(
        [("created_at", DESCENDING)],
        name="idx_usage_logs_created_at",
    )

    logger.info("MongoDB indexes ensured for database '%s'", db.name)
