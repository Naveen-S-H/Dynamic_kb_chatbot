import logging

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, PayloadSchemaType, VectorParams

from app.config import Settings

logger = logging.getLogger(__name__)

PAYLOAD_INDEXES: tuple[tuple[str, PayloadSchemaType], ...] = (
    ("is_active", PayloadSchemaType.BOOL),
    ("document_id", PayloadSchemaType.KEYWORD),
    ("source_id", PayloadSchemaType.KEYWORD),
)


def _extract_vector_size(vectors_config: object) -> int | None:
    """Extract configured vector dimension from a Qdrant collection info object."""
    if isinstance(vectors_config, VectorParams):
        return vectors_config.size
    if isinstance(vectors_config, dict) and vectors_config:
        first = next(iter(vectors_config.values()))
        if isinstance(first, VectorParams):
            return first.size
    return None


async def ensure_qdrant_collection(qdrant: AsyncQdrantClient, settings: Settings) -> None:
    """Idempotently create the Qdrant vector collection and required payload indexes."""
    collection = settings.qdrant_collection
    exists = await qdrant.collection_exists(collection_name=collection)

    if not exists:
        await qdrant.create_collection(
            collection_name=collection,
            vectors_config=VectorParams(
                size=settings.embedding_dim,
                distance=Distance.COSINE,
            ),
        )
        logger.info(
            "Created Qdrant collection '%s' (dim=%d, distance=Cosine)",
            collection,
            settings.embedding_dim,
        )
    else:
        info = await qdrant.get_collection(collection_name=collection)
        existing_dim = _extract_vector_size(info.config.params.vectors)
        if existing_dim is not None and existing_dim != settings.embedding_dim:
            raise RuntimeError(
                f"Qdrant collection '{collection}' has dimension {existing_dim}, "
                f"expected {settings.embedding_dim}."
            )

    for field_name, field_schema in PAYLOAD_INDEXES:
        await qdrant.create_payload_index(
            collection_name=collection,
            field_name=field_name,
            field_schema=field_schema,
        )

    logger.info("Qdrant payload indexes ensured for collection '%s'", collection)
