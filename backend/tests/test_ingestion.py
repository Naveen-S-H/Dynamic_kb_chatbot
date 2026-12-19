from datetime import datetime, timezone
import socket
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from bson import ObjectId
from httpx import ASGITransport, AsyncClient, MockTransport, Response as HttpxResponse
import pytest
from pymongo.errors import DuplicateKeyError
from qdrant_client.models import FilterSelector, PointIdsList

from app.config import Settings
from app.core.ingestion.chunker import chunk_markdown
from app.core.ingestion.extractor import extract_html_to_markdown, extract_plain_text
from app.core.ingestion.fetcher import build_safe_http_client, discover_sitemap_urls, fetch_single_url
from app.core.ingestion.ssrf import SSRFError, validate_url
from app.core.ingestion.sync import sync_source
from app.core.llm.fake import FakeLLMProvider
from app.core.security.passwords import hash_password
from app.deps import get_db, get_embedder, get_qdrant
from app.main import create_app


class _InMemoryCollection:
    """Minimal Motor collection fake supporting insert, find_one, find, update, delete, count."""

    def __init__(self, *, unique_fields: tuple[str, ...] = ()) -> None:
        self.docs: list[dict[str, Any]] = []
        self._unique_fields = unique_fields

    async def insert_one(self, document: dict[str, Any]) -> SimpleNamespace:
        for field in self._unique_fields:
            if field in document and any(d.get(field) == document[field] for d in self.docs):
                raise DuplicateKeyError(f"Duplicate {field}")
        stored = dict(document)
        stored.setdefault("_id", ObjectId())
        self.docs.append(stored)
        return SimpleNamespace(inserted_id=stored["_id"])

    async def find_one(self, query: dict[str, Any]) -> dict[str, Any] | None:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                return dict(doc)
        return None

    def find(self, query: dict[str, Any]) -> "_InMemoryCursor":
        matched = [dict(d) for d in self.docs if all(d.get(k) == v for k, v in query.items())]
        return _InMemoryCursor(matched)

    async def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> SimpleNamespace:
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                if "$set" in update:
                    doc.update(update["$set"])
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    async def delete_one(self, query: dict[str, Any]) -> SimpleNamespace:
        for idx, doc in enumerate(self.docs):
            if all(doc.get(k) == v for k, v in query.items()):
                del self.docs[idx]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)

    async def delete_many(self, query: dict[str, Any]) -> SimpleNamespace:
        before = len(self.docs)
        self.docs = [d for d in self.docs if not all(d.get(k) == v for k, v in query.items())]
        return SimpleNamespace(deleted_count=before - len(self.docs))

    async def count_documents(self, query: dict[str, Any]) -> int:
        return sum(1 for d in self.docs if all(d.get(k) == v for k, v in query.items()))


class _InMemoryCursor:
    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items

    def sort(self, field: str, direction: int) -> "_InMemoryCursor":
        self._items.sort(key=lambda d: d.get(field), reverse=(direction < 0))
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        if length is None:
            return list(self._items)
        return list(self._items[:length])


class FakeMongoDB:
    def __init__(self) -> None:
        self._cols = {
            "users": _InMemoryCollection(unique_fields=("email",)),
            "sources": _InMemoryCollection(unique_fields=("slug",)),
            "documents": _InMemoryCollection(),
        }

    def __getitem__(self, name: str) -> _InMemoryCollection:
        return self._cols[name]


class FakeQdrantClient:
    """In-memory Qdrant fake supporting upsert, delete (filter/ids), scroll, retrieve, set_payload."""

    def __init__(self) -> None:
        self.points: dict[str, SimpleNamespace] = {}
        self.operation_log: list[str] = []

    def _matches_filter(self, payload: dict[str, Any], flt: Any) -> bool:
        if flt is None:
            return True
        for cond in getattr(flt, "must", None) or []:
            if payload.get(cond.key) != cond.match.value:
                return False
        for cond in getattr(flt, "must_not", None) or []:
            if payload.get(cond.key) == cond.match.value:
                return False
        return True

    async def upsert(self, collection_name: str, points: list[Any]) -> None:
        self.operation_log.append("upsert")
        for pt in points:
            self.points[str(pt.id)] = SimpleNamespace(
                id=str(pt.id),
                vector=list(pt.vector),
                payload=dict(pt.payload or {}),
            )

    async def delete(self, collection_name: str, points_selector: Any) -> None:
        self.operation_log.append("delete")
        if isinstance(points_selector, PointIdsList):
            for pid in points_selector.points:
                self.points.pop(str(pid), None)
            return

        flt = points_selector.filter if isinstance(points_selector, FilterSelector) else points_selector
        to_remove = [
            pid for pid, rec in self.points.items() if self._matches_filter(rec.payload, flt)
        ]
        for pid in to_remove:
            del self.points[pid]

    async def scroll(
        self,
        collection_name: str,
        scroll_filter: Any = None,
        limit: int = 100,
        with_payload: bool = True,
        with_vectors: bool = False,
    ) -> tuple[list[SimpleNamespace], None]:
        matched = [
            rec for rec in self.points.values() if self._matches_filter(rec.payload, scroll_filter)
        ]
        return matched[:limit], None

    async def retrieve(
        self,
        collection_name: str,
        ids: list[str],
        with_payload: bool = True,
        with_vectors: bool = True,
    ) -> list[SimpleNamespace]:
        return [self.points[str(pid)] for pid in ids if str(pid) in self.points]

    async def set_payload(
        self,
        collection_name: str,
        payload: dict[str, Any],
        points: list[str],
    ) -> None:
        for pid in points:
            rec = self.points.get(str(pid))
            if rec is not None:
                rec.payload.update(payload)


class SpyEmbedder(FakeLLMProvider):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.embed_calls = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += 1
        return await super().embed(texts)


def _make_ingestion_settings(tmp_path: Any = "local_storage") -> Settings:
    return Settings(
        _env_file=None,
        mongo_url="mongodb://localhost:27017",
        mongo_db_name="test_db",
        qdrant_url="http://localhost:6335",
        qdrant_api_key="test-key",
        qdrant_collection="test_collection",
        google_api_key="test-google-key",
        auth_secret_key="super-secret-unit-test-key-32bytes",
        embedding_dim=3072,
        chunk_max_chars=1800,
        chunk_overlap_chars=200,
        crawl_delay_sec=0.0,
        local_storage_dir=str(tmp_path),
    )


def _public_dns_resolver(hostname: str, port: int, *args: Any, **kwargs: Any) -> list[Any]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://localhost:8000",
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.1/router",
        "http://[::1]:8000/",
        "http://[::ffff:127.0.0.1]/",
        "ftp://example.com/file.txt",
        "file:///etc/passwd",
    ],
)
def test_ssrf_guard_blocks_internal_and_non_http_urls(blocked_url: str) -> None:
    with pytest.raises(SSRFError):
        validate_url(blocked_url)


def test_ssrf_guard_blocks_dns_resolving_to_private_ip_and_allows_public() -> None:
    def _private_dns(hostname: str, port: int) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", port))]

    with pytest.raises(SSRFError, match="10.20.30.40"):
        validate_url("https://internal.corp.example", resolver=_private_dns)

    assert validate_url("https://docs.example.com/guide", resolver=_public_dns_resolver) == (
        "https://docs.example.com/guide"
    )


@pytest.mark.asyncio
async def test_ssrf_redirect_hook_blocks_302_to_localhost() -> None:
    def _handler(request: Any) -> HttpxResponse:
        if request.url.host == "public.example.com":
            return HttpxResponse(302, headers={"Location": "http://127.0.0.1:8001/admin/ping"})
        return HttpxResponse(200, text="should never reach")

    def _mock_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any) -> list[Any]:
        if host == "public.example.com":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]

    settings = _make_ingestion_settings()
    with patch("app.core.ingestion.ssrf.socket.getaddrinfo", side_effect=_mock_getaddrinfo):
        async with build_safe_http_client(transport=MockTransport(_handler)) as client:
            with pytest.raises(SSRFError):
                await fetch_single_url("https://public.example.com/start", settings, client=client)


def test_chunker_preserves_heading_path_ignores_code_comments_and_respects_overlap() -> None:
    md = (
        "# Pricing\n\n"
        "General pricing overview.\n\n"
        "## Enterprise Plans\n\n"
        "```python\n# not a heading\nprint('hello')\n```\n\n"
        + ("Enterprise feature detail sentence. " * 25)
    )
    chunks = chunk_markdown(md, max_chars=260, overlap_chars=40)
    assert len(chunks) >= 3
    assert chunks[0].heading_path == "Pricing"
    assert chunks[0].text.startswith("[Pricing]\n\n")
    assert all(c.heading_path == "Pricing > Enterprise Plans" for c in chunks[1:])
    assert all(len(c.text) <= 260 for c in chunks)
    # Sequential indices
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))


def test_chunker_does_not_slide_by_one_char_when_early_newline_is_inside_overlap() -> None:
    # Regression test: an early paragraph break within the first `overlap` chars
    # must not trap _split_long_block into advancing by 1 char per chunk.
    body = "Intro line.\n\n" + ("word " * 120)
    chunks = chunk_markdown(body, max_chars=250, overlap_chars=50)
    assert len(chunks) <= 6
    assert all(len(c.text) <= 250 for c in chunks)


@pytest.mark.asyncio
async def test_sitemap_discovery_parses_sitemapindex_and_urlset() -> None:
    def _handler(request: Any) -> HttpxResponse:
        if request.url.path == "/sitemap.xml":
            xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                "<sitemap><loc>https://docs.example.com/sub-sitemap.xml</loc></sitemap>"
                "</sitemapindex>"
            )
            return HttpxResponse(200, content=xml.encode(), headers={"content-type": "application/xml"})
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            "<url><loc>https://docs.example.com/a#frag</loc></url>"
            "<url><loc>https://external.other.com/skip</loc></url>"
            "<url><loc>https://docs.example.com/b</loc></url>"
            "</urlset>"
        )
        return HttpxResponse(200, content=xml.encode(), headers={"content-type": "application/xml"})

    settings = _make_ingestion_settings()
    with patch("app.core.ingestion.ssrf.socket.getaddrinfo", side_effect=_public_dns_resolver):
        async with build_safe_http_client(transport=MockTransport(_handler)) as client:
            urls = await discover_sitemap_urls(
                "https://docs.example.com/sitemap.xml",
                settings,
                client=client,
            )

    assert urls == ["https://docs.example.com/a", "https://docs.example.com/b"]


@pytest.mark.asyncio
async def test_sync_idempotency_content_change_upsert_before_delete_and_404_cleanup(tmp_path) -> None:
    db = FakeMongoDB()
    qdrant = FakeQdrantClient()
    embedder = SpyEmbedder(embedding_dim=3072)
    settings = _make_ingestion_settings(tmp_path)

    page_state = {"status": 200, "html": "<html><title>Guide</title><body><h1>Intro</h1><p>Version one content.</p></body></html>"}

    def _handler(request: Any) -> HttpxResponse:
        if page_state["status"] == 404:
            return HttpxResponse(404, text="Not Found")
        return HttpxResponse(
            200,
            text=page_state["html"],
            headers={"content-type": "text/html"},
        )

    source_id = str(ObjectId())
    await db["sources"].insert_one(
        {
            "_id": ObjectId(source_id),
            "name": "Guide",
            "slug": "guide",
            "type": "url",
            "url": "https://docs.example.com/guide",
            "crawl": False,
            "status": "pending",
            "created_at": datetime.now(timezone.utc),
        }
    )

    with patch("app.core.ingestion.ssrf.socket.getaddrinfo", side_effect=_public_dns_resolver):
        async with build_safe_http_client(transport=MockTransport(_handler)) as client:
            # 1. First sync embeds and upserts
            stats1 = await sync_source(source_id, db, qdrant, embedder, settings, http_client=client)  # type: ignore[arg-type]
            assert stats1["processed"] == 1
            assert embedder.embed_calls == 1
            first_point_ids = set(qdrant.points.keys())
            assert len(first_point_ids) >= 1

            # 2. Second sync with identical content skips embedding completely
            stats2 = await sync_source(source_id, db, qdrant, embedder, settings, http_client=client)  # type: ignore[arg-type]
            assert stats2["skipped"] == 1
            assert embedder.embed_calls == 1
            assert set(qdrant.points.keys()) == first_point_ids

            # 3. Third sync with changed content upserts new points BEFORE deleting stale ones
            qdrant.operation_log.clear()
            page_state["html"] = "<html><title>Guide</title><body><h1>Intro</h1><p>Version two updated content!</p></body></html>"
            stats3 = await sync_source(source_id, db, qdrant, embedder, settings, http_client=client)  # type: ignore[arg-type]
            assert stats3["processed"] == 1
            assert embedder.embed_calls == 2
            assert qdrant.operation_log[:2] == ["upsert", "delete"]
            second_point_ids = set(qdrant.points.keys())
            assert first_point_ids.isdisjoint(second_point_ids)

            # 4. Fourth sync returning 404 removes vectors and marks document deleted
            page_state["status"] = 404
            stats4 = await sync_source(source_id, db, qdrant, embedder, settings, http_client=client)  # type: ignore[arg-type]
            assert stats4["deleted"] == 1
            assert len(qdrant.points) == 0
            doc = await db["documents"].find_one({"source_id": source_id})
            assert doc is not None and doc["status"] == "deleted"


@pytest.mark.asyncio
async def test_admin_sources_rbac_chunk_edit_toggle_and_cascade_delete(tmp_path) -> None:
    db = FakeMongoDB()
    qdrant = FakeQdrantClient()
    embedder = SpyEmbedder(embedding_dim=3072)
    settings = _make_ingestion_settings(tmp_path)

    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "user@example.com",
            "name": "User",
            "password_hash": hash_password("user-pass-123"),
            "role": "user",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )
    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "admin@example.com",
            "name": "Admin",
            "password_hash": hash_password("admin-pass-123"),
            "role": "admin",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )

    app = create_app(settings=settings)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_qdrant] = lambda: qdrant
    app.dependency_overrides[get_embedder] = lambda: embedder

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Standard user is rejected with 403
        await client.post("/auth/login", json={"email": "user@example.com", "password": "user-pass-123"})
        assert (await client.get("/admin/sources")).status_code == 403
        assert (
            await client.post(
                "/admin/sources",
                json={"type": "text", "name": "Blocked", "raw_text": "nope"},
            )
        ).status_code == 403

        # Admin logs in
        client.cookies.clear()
        await client.post("/auth/login", json={"email": "admin@example.com", "password": "admin-pass-123"})

        # SSRF blocked synchronously on POST /admin/sources
        ssrf_resp = await client.post(
            "/admin/sources",
            json={"type": "url", "name": "Metadata", "url": "http://169.254.169.254/latest"},
        )
        assert ssrf_resp.status_code == 400

        # Create text source (triggers BackgroundTasks sync)
        create_resp = await client.post(
            "/admin/sources",
            json={
                "type": "text",
                "name": "Company FAQ",
                "raw_text": "# Refunds\n\nFull refunds within 30 days.",
            },
        )
        assert create_resp.status_code == 201
        source_id = create_resp.json()["id"]
        assert embedder.embed_calls == 1

        docs_resp = await client.get(f"/admin/sources/{source_id}/documents")
        assert docs_resp.status_code == 200
        docs = docs_resp.json()
        assert len(docs) == 1
        doc_id = docs[0]["id"]

        chunks_resp = await client.get(f"/admin/documents/{doc_id}/chunks")
        assert chunks_resp.status_code == 200
        chunks = chunks_resp.json()
        assert len(chunks) == 1
        point_id = chunks[0]["point_id"]

        # Toggle is_active=False without re-embedding
        toggle_resp = await client.patch(
            f"/admin/chunks/{point_id}",
            json={"is_active": False},
        )
        assert toggle_resp.status_code == 200
        assert toggle_resp.json()["is_active"] is False
        assert embedder.embed_calls == 1

        # Edit text -> re-embeds and updates payload
        edit_resp = await client.patch(
            f"/admin/chunks/{point_id}",
            json={"text": "[Refunds]\n\nFull refunds within 45 days.", "is_active": True},
        )
        assert edit_resp.status_code == 200
        assert edit_resp.json()["is_active"] is True
        assert "45 days" in edit_resp.json()["text"]
        assert embedder.embed_calls == 2

        # Delete source cascades to MongoDB documents & Qdrant vectors
        del_resp = await client.delete(f"/admin/sources/{source_id}")
        assert del_resp.status_code == 200
        assert len(qdrant.points) == 0
        assert await db["documents"].count_documents({"source_id": source_id}) == 0
        assert await db["sources"].count_documents({"_id": ObjectId(source_id)}) == 0


def _make_minimal_pdf(text: str = "Hello Dynamic Knowledge Base PDF") -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    body = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("latin-1") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    for obj in objects:
        offsets.append(len(body))
        body.extend(obj)
    xref_pos = len(body)
    body.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("latin-1"))
    for off in offsets[1:]:
        body.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    body.extend(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "latin-1"
        )
    )
    return bytes(body)


@pytest.mark.asyncio
async def test_admin_pdf_multipart_upload_and_validation(tmp_path) -> None:
    db = FakeMongoDB()
    qdrant = FakeQdrantClient()
    embedder = SpyEmbedder(embedding_dim=3072)
    settings = _make_ingestion_settings(tmp_path)

    await db["users"].insert_one(
        {
            "_id": ObjectId(),
            "email": "admin@example.com",
            "name": "Admin",
            "password_hash": hash_password("admin-pass-123"),
            "role": "admin",
            "is_active": True,
            "created_at": datetime.now(timezone.utc),
        }
    )

    app = create_app(settings=settings)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_qdrant] = lambda: qdrant
    app.dependency_overrides[get_embedder] = lambda: embedder

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post(
            "/auth/login",
            json={"email": "admin@example.com", "password": "admin-pass-123"},
        )

        # Invalid non-PDF upload rejected with 400
        bad_resp = await client.post(
            "/admin/sources",
            data={"type": "pdf", "name": "Bad File"},
            files={"file": ("not_a_pdf.txt", b"plain text", "text/plain")},
        )
        assert bad_resp.status_code == 400

        # Valid multipart PDF upload succeeds and indexes chunks
        pdf_bytes = _make_minimal_pdf("Refund policy allows returns within 30 days.")
        ok_resp = await client.post(
            "/admin/sources",
            data={"type": "pdf", "name": "Policy PDF"},
            files={"file": ("policy.pdf", pdf_bytes, "application/pdf")},
        )
        assert ok_resp.status_code == 201
        source_id = ok_resp.json()["id"]
        assert embedder.embed_calls == 1
        assert len(qdrant.points) == 1

        docs = (await client.get(f"/admin/sources/{source_id}/documents")).json()
        assert len(docs) == 1
        assert docs[0]["status"] == "active"

        # Delete cleans up Qdrant points and uploaded file
        del_resp = await client.delete(f"/admin/sources/{source_id}")
        assert del_resp.status_code == 200
        assert len(qdrant.points) == 0
        assert list((tmp_path / "uploads").glob("*")) == []
