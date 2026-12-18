import asyncio
from collections.abc import Callable
import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

import httpx

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class SSRFError(ValueError):
    """Raised when an outbound URL targets a blocked scheme, host, or non-public IP."""


def _is_public_ip(ip: IPAddress) -> bool:
    """Return True only when `ip` (and any IPv4-mapped form) is globally routable."""
    candidates: list[IPAddress] = [ip]
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        candidates.append(ip.ipv4_mapped)

    for candidate in candidates:
        if (
            candidate.is_private
            or candidate.is_loopback
            or candidate.is_link_local
            or candidate.is_reserved
            or candidate.is_multicast
            or candidate.is_unspecified
            or not candidate.is_global
        ):
            return False
    return True


def _default_resolver(hostname: str, port: int) -> list[Any]:
    return socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)


def validate_url(
    url: str,
    *,
    resolver: Callable[[str, int], list[Any]] = _default_resolver,
) -> str:
    """Validate URL scheme, host, and resolved DNS IPs against SSRF rules."""
    cleaned = url.strip()
    if not cleaned:
        raise SSRFError("URL cannot be empty.")

    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise SSRFError(f"Blocked URL scheme '{parsed.scheme}': only http/https are allowed.")

    if parsed.username or parsed.password:
        raise SSRFError("URLs containing embedded credentials are not allowed.")

    hostname = (parsed.hostname or "").strip()
    if not hostname:
        raise SSRFError("URL must contain a valid hostname.")

    lower_host = hostname.lower()
    if lower_host == "localhost" or lower_host.endswith(".localhost"):
        raise SSRFError(f"Blocked local hostname '{hostname}'.")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SSRFError(f"Invalid URL port in '{cleaned}'.") from exc

    # Direct IP literal check (handles IPv4, IPv6, and integer/octal forms parsed by urlsplit).
    try:
        literal_ip = ipaddress.ip_address(hostname)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_public_ip(literal_ip):
            raise SSRFError(f"Blocked non-public IP address '{literal_ip}'.")
        return cleaned

    try:
        addr_infos = resolver(hostname, port)
    except socket.gaierror as exc:
        raise SSRFError(f"DNS resolution failed for '{hostname}': {exc}") from exc

    if not addr_infos:
        raise SSRFError(f"DNS resolution returned no addresses for '{hostname}'.")

    for info in addr_infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError as exc:
            raise SSRFError(f"Invalid resolved IP '{raw_ip}' for '{hostname}'.") from exc

        if not _is_public_ip(resolved_ip):
            raise SSRFError(
                f"Blocked host '{hostname}' resolving to non-public IP '{resolved_ip}'."
            )

    return cleaned


async def validate_url_async(
    url: str,
    *,
    resolver: Callable[[str, int], list[Any]] = _default_resolver,
) -> str:
    """Async wrapper running DNS resolution off the event loop."""
    return await asyncio.to_thread(validate_url, url, resolver=resolver)


async def ssrf_redirect_hook(request: httpx.Request) -> None:
    """httpx request hook validating every initial request and redirect hop."""
    await validate_url_async(str(request.url))
