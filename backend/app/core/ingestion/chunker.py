from dataclasses import dataclass
import re

_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_FENCE_RE = re.compile(r"^```")


@dataclass(frozen=True, slots=True)
class TextChunk:
    """A single heading-aware chunk ready for embedding and Qdrant storage."""

    chunk_index: int
    heading_path: str
    text: str


def _split_long_block(text: str, max_len: int, overlap: int) -> list[str]:
    """Split an oversized section cleanly at paragraph, line, or word boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_len:
        return [cleaned]

    chunks: list[str] = []
    start = 0
    total = len(cleaned)

    while start < total:
        end = min(start + max_len, total)
        if end < total:
            min_split = min(end - 1, start + overlap + 1)
            split_at = cleaned.rfind("\n\n", min_split, end)
            if split_at < min_split:
                split_at = cleaned.rfind("\n", min_split, end)
            if split_at < min_split:
                split_at = cleaned.rfind(". ", min_split, end)
                if split_at >= min_split:
                    split_at += 1
            if split_at < min_split:
                split_at = cleaned.rfind(" ", min_split, end)
            if split_at >= min_split:
                end = split_at

        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)

        if end >= total:
            break

        next_start = max(end - overlap, start + 1)
        start = next_start

    return chunks


def chunk_markdown(
    markdown: str,
    *,
    max_chars: int = 1800,
    overlap_chars: int = 200,
) -> list[TextChunk]:
    """Split Markdown along #/##/### headings while preserving heading_path context."""
    if overlap_chars >= max_chars:
        raise ValueError("overlap_chars must be smaller than max_chars.")

    lines = markdown.replace("\r\n", "\n").splitlines()
    heading_stack: list[tuple[int, str]] = []
    sections: list[tuple[str, str]] = []
    buffer: list[str] = []
    in_code_fence = False

    def _current_path() -> str:
        return " > ".join(title for _, title in heading_stack)

    def _flush_section() -> None:
        nonlocal buffer
        body = "\n".join(buffer).strip()
        if body:
            sections.append((_current_path(), body))
        buffer = []

    for line in lines:
        if _FENCE_RE.match(line.strip()):
            in_code_fence = not in_code_fence
            buffer.append(line)
            continue

        if not in_code_fence:
            match = _HEADING_RE.match(line)
            if match:
                _flush_section()
                level = len(match.group(1))
                title = match.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))
                continue

        buffer.append(line)

    _flush_section()

    # Handle heading-only documents cleanly if there were headings but no body text.
    if not sections and heading_stack:
        sections.append((_current_path(), _current_path()))

    chunks: list[TextChunk] = []
    for heading_path, body in sections:
        prefix = f"[{heading_path}]\n\n" if heading_path else ""
        available = max(100, max_chars - len(prefix))
        effective_overlap = min(overlap_chars, available // 2)

        for slice_text in _split_long_block(body, available, effective_overlap):
            full_text = f"{prefix}{slice_text}" if prefix else slice_text
            chunks.append(
                TextChunk(
                    chunk_index=len(chunks),
                    heading_path=heading_path,
                    text=full_text,
                )
            )

    return chunks
