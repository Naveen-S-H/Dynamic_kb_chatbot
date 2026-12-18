import asyncio
from dataclasses import dataclass
import hashlib
import io

from bs4 import BeautifulSoup
from pypdf import PdfReader
import trafilatura


@dataclass(frozen=True, slots=True)
class ExtractedContent:
    """Normalized extracted document text, title, and deterministic SHA-256 hash."""

    title: str
    markdown: str
    content_hash: str


def compute_content_hash(text: str) -> str:
    """Compute SHA-256 hex digest over normalized document content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_text(text: str) -> str:
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").splitlines()).strip()


def _extract_html_sync(html_bytes: bytes, url: str) -> ExtractedContent:
    html = html_bytes.decode("utf-8", errors="replace")
    extracted = trafilatura.extract(
        html,
        url=url,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        favor_precision=True,
    )
    metadata = trafilatura.extract_metadata(html)
    title = (metadata.title if metadata and metadata.title else "") or ""

    if not title or not extracted:
        soup = BeautifulSoup(html, "html.parser")
        if not title and soup.title and soup.title.string:
            title = soup.title.string.strip()
        if not extracted:
            for tag in soup(["script", "style", "noscript", "nav", "footer"]):
                tag.decompose()
            extracted = soup.get_text(separator="\n")

    normalized_md = _normalize_text(extracted or "")
    final_title = title.strip() or url
    return ExtractedContent(
        title=final_title,
        markdown=normalized_md,
        content_hash=compute_content_hash(normalized_md),
    )


async def extract_html_to_markdown(html_bytes: bytes, url: str) -> ExtractedContent:
    """Extract clean Markdown and title from HTML bytes off the event loop."""
    return await asyncio.to_thread(_extract_html_sync, html_bytes, url)


def _extract_pdf_sync(pdf_bytes: bytes, fallback_title: str) -> ExtractedContent:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    meta_title = ""
    if reader.metadata and getattr(reader.metadata, "title", None):
        meta_title = str(reader.metadata.title).strip()

    page_sections: list[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        raw_text = _normalize_text(page.extract_text() or "")
        if raw_text:
            page_sections.append(f"## Page {idx}\n\n{raw_text}")

    markdown = "\n\n".join(page_sections).strip()
    return ExtractedContent(
        title=meta_title or fallback_title,
        markdown=markdown,
        content_hash=compute_content_hash(markdown),
    )


async def extract_pdf_to_markdown(
    pdf_bytes: bytes,
    fallback_title: str = "PDF Document",
) -> ExtractedContent:
    """Extract Markdown-formatted page text from PDF bytes off the event loop."""
    return await asyncio.to_thread(_extract_pdf_sync, pdf_bytes, fallback_title)


def extract_plain_text(text: str, title: str = "Text Document") -> ExtractedContent:
    """Normalize plain text / Markdown input and compute its SHA-256 content_hash."""
    normalized = _normalize_text(text)
    return ExtractedContent(
        title=title.strip() or "Text Document",
        markdown=normalized,
        content_hash=compute_content_hash(normalized),
    )
