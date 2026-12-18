from pydantic import BaseModel, Field
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue

from app.config import Settings
from app.core.llm.base import LLMProvider


class RetrievedChunk(BaseModel):
    """A single Qdrant vector hit passing active and similarity checks."""

    point_id: str
    text: str
    title: str
    url: str
    heading_path: str = ""
    score: float
    document_id: str = ""
    source_id: str = ""


class Citation(BaseModel):
    """Deduplicated source reference returned to the UI."""

    title: str
    url: str
    heading_path: str = ""
    score: float


class RetrievalResult(BaseModel):
    """Structured outcome of a knowledge-base semantic search."""

    query: str
    chunks: list[RetrievedChunk] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    has_sufficient_evidence: bool = False


async def retrieve_context(
    query: str,
    qdrant: AsyncQdrantClient,
    embedding_provider: LLMProvider,
    settings: Settings,
    *,
    top_k: int | None = None,
    similarity_threshold: float | None = None,
) -> RetrievalResult:
    """Embed `query`, search active Qdrant chunks, filter by threshold, and deduplicate citations."""
    cleaned_query = query.strip()
    if not cleaned_query:
        return RetrievalResult(query=cleaned_query)

    effective_top_k = top_k if top_k is not None else settings.rag_top_k
    effective_threshold = (
        similarity_threshold
        if similarity_threshold is not None
        else settings.similarity_threshold
    )

    vectors = await embedding_provider.embed([cleaned_query])
    query_vector = vectors[0]

    response = await qdrant.query_points(
        collection_name=settings.qdrant_collection,
        query=query_vector,
        query_filter=Filter(
            must=[FieldCondition(key="is_active", match=MatchValue(value=True))]
        ),
        limit=effective_top_k,
        with_payload=True,
    )

    chunks: list[RetrievedChunk] = []
    best_citations: dict[tuple[str, str], Citation] = {}

    for point in getattr(response, "points", []) or []:
        payload = dict(getattr(point, "payload", None) or {})
        if payload.get("is_active") is not True:
            continue

        score = float(getattr(point, "score", 0.0) or 0.0)
        if score < effective_threshold:
            continue

        title = str(payload.get("title") or payload.get("url") or "Document")
        url = str(payload.get("url") or "")
        heading_path = str(payload.get("heading_path") or "")
        text = str(payload.get("text") or "").strip()
        if not text:
            continue

        chunks.append(
            RetrievedChunk(
                point_id=str(point.id),
                text=text,
                title=title,
                url=url,
                heading_path=heading_path,
                score=round(score, 4),
                document_id=str(payload.get("document_id") or ""),
                source_id=str(payload.get("source_id") or ""),
            )
        )

        cit_key = (url, heading_path)
        existing_cit = best_citations.get(cit_key)
        rounded_score = round(score, 4)
        if existing_cit is None or rounded_score > existing_cit.score:
            best_citations[cit_key] = Citation(
                title=title,
                url=url,
                heading_path=heading_path,
                score=rounded_score,
            )

    citations = sorted(best_citations.values(), key=lambda c: c.score, reverse=True)
    return RetrievalResult(
        query=cleaned_query,
        chunks=chunks,
        citations=citations,
        has_sufficient_evidence=len(chunks) > 0,
    )
