import asyncio
from collections import deque
from dataclasses import dataclass
import logging
from urllib.parse import urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser
import xml.etree.ElementTree as ET

from bs4 import BeautifulSoup
import httpx

from app.config import Settings
from app.core.ingestion.ssrf import ssrf_redirect_hook, validate_url_async

logger = logging.getLogger(__name__)

_USER_AGENT = "DynamicKBBot/1.0 (+https://example.local/bot)"
_MAX_FETCH_RETRIES = 2


@dataclass(frozen=True, slots=True)
class FetchedPage:
    """Raw HTTP fetch result for one URL."""

    url: str
    status_code: int
    content_type: str
    content: bytes
    is_not_found: bool = False


def normalize_url(url: str) -> str:
    """Strip URL fragments and normalize scheme/host casing."""
    defragged, _ = urldefrag(url.strip())
    parts = urlsplit(defragged)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()
    path = parts.path or "/"
    normalized = f"{scheme}://{netloc}{path}"
    if parts.query:
        normalized = f"{normalized}?{parts.query}"
    return normalized


def is_same_domain(base_url: str, target_url: str) -> bool:
    """Return True if both URLs share the exact same normalized netloc."""
    return urlsplit(base_url).netloc.lower() == urlsplit(target_url).netloc.lower()


def build_safe_http_client(
    *,
    timeout_sec: float = 15.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Create an AsyncClient wired with the SSRF redirect-validation hook."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_sec),
        follow_redirects=True,
        max_redirects=5,
        headers={"User-Agent": _USER_AGENT},
        event_hooks={"request": [ssrf_redirect_hook]},
        transport=transport,
    )


async def _fetch_with_limits(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    max_retries: int = _MAX_FETCH_RETRIES,
) -> FetchedPage:
    """Fetch a single URL with SSRF check, retry on 429/5xx, and byte-size cap."""
    await validate_url_async(url)

    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            async with client.stream("GET", url) as response:
                final_url = normalize_url(str(response.url))
                await validate_url_async(final_url)

                if response.status_code in {404, 410}:
                    return FetchedPage(
                        url=final_url,
                        status_code=response.status_code,
                        content_type="",
                        content=b"",
                        is_not_found=True,
                    )

                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < max_retries:
                        await asyncio.sleep(0.5 * (2**attempt))
                        continue
                    response.raise_for_status()

                response.raise_for_status()

                content_length = response.headers.get("content-length")
                if content_length and content_length.isdigit() and int(content_length) > max_bytes:
                    raise ValueError(
                        f"Response size {content_length} exceeds max limit of {max_bytes} bytes."
                    )

                chunks: list[bytes] = []
                total_bytes = 0
                async for chunk in response.aiter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise ValueError(
                            f"Response stream exceeded max limit of {max_bytes} bytes."
                        )
                    chunks.append(chunk)

                content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                return FetchedPage(
                    url=final_url,
                    status_code=response.status_code,
                    content_type=content_type,
                    content=b"".join(chunks),
                    is_not_found=False,
                )
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_exc = exc
            if attempt < max_retries:
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            raise

    assert last_exc is not None
    raise last_exc


async def _load_robots_parser(
    client: httpx.AsyncClient,
    seed_url: str,
    *,
    max_bytes: int,
) -> RobotFileParser:
    """Fetch and parse robots.txt for `seed_url`'s origin (allow-all if absent)."""
    parts = urlsplit(seed_url)
    robots_url = f"{parts.scheme.lower()}://{parts.netloc.lower()}/robots.txt"
    parser = RobotFileParser()
    parser.set_url(robots_url)

    try:
        page = await _fetch_with_limits(client, robots_url, max_bytes=min(max_bytes, 512_000), max_retries=0)
        if page.is_not_found or not page.content:
            parser.allow_all = True
        else:
            parser.parse(page.content.decode("utf-8", errors="replace").splitlines())
    except Exception:
        parser.allow_all = True

    return parser


def _extract_links(html_bytes: bytes, base_url: str) -> list[str]:
    """Extract normalized HTTP/HTTPS same-domain links from an HTML document."""
    soup = BeautifulSoup(html_bytes.decode("utf-8", errors="replace"), "html.parser")
    links: list[str] = []
    for tag in soup.find_all("a", href=True):
        href = str(tag["href"]).strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        absolute = normalize_url(urljoin(base_url, href))
        scheme = urlsplit(absolute).scheme.lower()
        if scheme in {"http", "https"} and is_same_domain(base_url, absolute):
            links.append(absolute)
    return links


async def fetch_single_url(
    url: str,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> FetchedPage:
    """Fetch one URL safely using configured size limits and SSRF protection."""
    max_bytes = settings.max_file_size_mb * 1024 * 1024
    normalized = normalize_url(url)

    if client is not None:
        return await _fetch_with_limits(client, normalized, max_bytes=max_bytes)

    async with build_safe_http_client() as managed_client:
        return await _fetch_with_limits(managed_client, normalized, max_bytes=max_bytes)


async def crawl_website(
    seed_url: str,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> list[FetchedPage]:
    """Politely BFS-crawl same-domain pages respecting robots.txt, depth, and page caps."""
    max_bytes = settings.max_file_size_mb * 1024 * 1024
    start_url = normalize_url(seed_url)

    async def _run(active_client: httpx.AsyncClient) -> list[FetchedPage]:
        robots = await _load_robots_parser(active_client, start_url, max_bytes=max_bytes)
        queue: deque[tuple[str, int]] = deque([(start_url, 0)])
        visited: set[str] = {start_url}
        results: list[FetchedPage] = []

        while queue and len(results) < settings.max_crawl_pages:
            current_url, depth = queue.popleft()
            if not robots.can_fetch(_USER_AGENT, current_url):
                logger.info("Skipping URL disallowed by robots.txt: %s", current_url)
                continue

            if results and settings.crawl_delay_sec > 0:
                await asyncio.sleep(settings.crawl_delay_sec)

            try:
                page = await _fetch_with_limits(active_client, current_url, max_bytes=max_bytes)
            except Exception as exc:
                if depth == 0:
                    raise
                logger.warning("Skipping unreachable crawled URL %s: %s", current_url, exc)
                continue

            results.append(page)

            if (
                not page.is_not_found
                and depth < settings.max_crawl_depth
                and ("html" in page.content_type or not page.content_type)
            ):
                for child_url in _extract_links(page.content, page.url):
                    if child_url not in visited and len(visited) < settings.max_crawl_pages * 3:
                        visited.add(child_url)
                        queue.append((child_url, depth + 1))

        return results

    if client is not None:
        return await _run(client)

    async with build_safe_http_client() as managed_client:
        return await _run(managed_client)


def _strip_xml_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


async def discover_sitemap_urls(
    sitemap_url: str,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> list[str]:
    """Parse XML sitemap.xml (including <sitemapindex>) into bounded same-domain URLs."""
    max_bytes = settings.max_file_size_mb * 1024 * 1024
    root_sitemap = normalize_url(sitemap_url)

    async def _run(active_client: httpx.AsyncClient) -> list[str]:
        seen_sitemaps: set[str] = set()
        discovered: list[str] = []
        seen_urls: set[str] = set()
        pending: deque[str] = deque([root_sitemap])

        while pending and len(discovered) < settings.max_crawl_pages:
            current_sm = pending.popleft()
            if current_sm in seen_sitemaps:
                continue
            seen_sitemaps.add(current_sm)

            page = await _fetch_with_limits(active_client, current_sm, max_bytes=max_bytes)
            if page.is_not_found or not page.content:
                continue

            root = ET.fromstring(page.content.decode("utf-8", errors="replace"))
            root_tag = _strip_xml_ns(root.tag)

            if root_tag == "sitemapindex":
                for elem in root:
                    if _strip_xml_ns(elem.tag) == "sitemap":
                        for child in elem:
                            if _strip_xml_ns(child.tag) == "loc" and child.text:
                                sm_loc = normalize_url(child.text)
                                if is_same_domain(root_sitemap, sm_loc):
                                    pending.append(sm_loc)
            elif root_tag == "urlset":
                for elem in root:
                    if _strip_xml_ns(elem.tag) == "url":
                        for child in elem:
                            if _strip_xml_ns(child.tag) == "loc" and child.text:
                                target = normalize_url(child.text)
                                if (
                                    is_same_domain(root_sitemap, target)
                                    and target not in seen_urls
                                ):
                                    seen_urls.add(target)
                                    discovered.append(target)
                                    if len(discovered) >= settings.max_crawl_pages:
                                        break
                    if len(discovered) >= settings.max_crawl_pages:
                        break

        return discovered

    if client is not None:
        return await _run(client)

    async with build_safe_http_client() as managed_client:
        return await _run(managed_client)
