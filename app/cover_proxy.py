"""Item covers fetched by the server and served from this origin.

The wall used to load every cover straight from the host it was saved from. Hosts that
check the Referer (Bilibili's i*.hdslb.com) answered 403 in WebKit, and GitHub's generated
repository cards (opengraph.githubassets.com) answered 429 when a wall asked for many at
once; each showed up as a failed request in the browser console. Now the browser asks
OmniKeep for an item's cover; the server fetches it once, keeps it on disk and answers
200 with the image, or 204 when there is nothing to show (with Retry-After when asking
again later may help). A 204 is not an error, so a missing cover costs no console noise.

Guarding the fetch (SSRF):
  - the route takes an item id, never an address: only the cover saved on that item is
    fetched, so a caller cannot point the server anywhere new;
  - the address must be public HTTP(S) on port 80/443, and the public-only client of
    app/network.py re-checks every redirect and every resolved IP;
  - one fetch reads at most MAX_BYTES within FETCH_TIMEOUT, follows at most MAX_REDIRECTS;
  - only raster formats recognised by their first bytes are kept (no SVG, which is a
    document that can run script), and the response forbids sniffing and scripts.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import httpx

from app.config import settings
from app.network import UnsafeURL, is_safe_url, public_http_client

logger = logging.getLogger("omnikeep.cover")

MAX_BYTES = 8 * 1024 * 1024
FETCH_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
MAX_REDIRECTS = 3
# How long a failure is remembered before the host is asked again.
RETRY_SOON = 10 * 60          # rate limit, timeout, server error: likely to pass
RETRY_LATER = 24 * 60 * 60    # not found, forbidden, not an image: unlikely to change
# A host that answered 429 is left alone this long (or its Retry-After, up to the cap).
HOST_COOLDOWN = 60
HOST_COOLDOWN_CAP = 10 * 60
# Fetches in flight at once, overall and per host.
MAX_PARALLEL = 6
MAX_PER_HOST = 2

FETCH_HEADERS = {
    # A browser-like agent: some image CDNs refuse an empty or library agent.
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif;q=0.9,*/*;q=0.1",
    # No Referer: hosts with hotlink protection (hdslb.com) let a request without one through.
}

RESPONSE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cross-Origin-Resource-Policy": "same-origin",
}


def sniff_image(data: bytes) -> Optional[str]:
    """The media type of a raster image from its first bytes, or None for anything else."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return "image/avif"
    return None


def cover_address(raw: Optional[str]) -> str:
    """The saved cover when it is one the server may fetch, else an empty string."""
    url = (raw or "").strip()
    if not url or len(url) > 2048 or not is_safe_url(url):
        return ""
    return url


def cache_dir() -> Path:
    return Path(settings.COVER_CACHE_DIR)


def _key(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _read_cached(key: str) -> Optional[tuple[bytes, str]]:
    path = cache_dir() / f"{key}.img"
    try:
        data = path.read_bytes()
    except OSError:
        return None
    media = sniff_image(data)
    return (data, media) if media else None


def _read_miss(key: str) -> Optional[float]:
    """Seconds until a remembered failure may be retried, or None when there is none."""
    path = cache_dir() / f"{key}.miss"
    try:
        until = float(json.loads(path.read_text("utf-8"))["until"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    left = until - time.time()
    return left if left > 0 else None


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _write_hit(key: str, data: bytes) -> None:
    # The cache only saves fetches: a folder that cannot be written still serves the image.
    try:
        _atomic_write(cache_dir() / f"{key}.img", data)
        (cache_dir() / f"{key}.miss").unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("cover cache not written (%s)", type(exc).__name__)


def _write_miss(key: str, status: str, seconds: float) -> None:
    payload = json.dumps({"until": time.time() + seconds, "status": status}).encode("utf-8")
    try:
        _atomic_write(cache_dir() / f"{key}.miss", payload)
    except OSError as exc:
        logger.warning("cover cache not written (%s)", type(exc).__name__)


class _Limits:
    """Semaphores and locks of the running event loop (tests run several loops in turn)."""

    def __init__(self) -> None:
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.overall = asyncio.Semaphore(MAX_PARALLEL)
        self.hosts: dict[str, asyncio.Semaphore] = {}
        self.keys: dict[str, asyncio.Lock] = {}

    def current(self) -> "_Limits":
        loop = asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop = loop
            self.overall = asyncio.Semaphore(MAX_PARALLEL)
            self.hosts.clear()
            self.keys.clear()
        return self

    def host(self, name: str) -> asyncio.Semaphore:
        return self.hosts.setdefault(name, asyncio.Semaphore(MAX_PER_HOST))

    def key(self, name: str) -> asyncio.Lock:
        if len(self.keys) > 2048:
            for stale in [k for k, lock in self.keys.items() if not lock.locked()]:
                del self.keys[stale]
        return self.keys.setdefault(name, asyncio.Lock())


_limits = _Limits()
# host -> time.time() until which it is not asked (it answered 429)
_host_cooldown: dict[str, float] = {}


def _retry_after(value: Optional[str]) -> float:
    try:
        seconds = float(value) if value else HOST_COOLDOWN
    except ValueError:
        seconds = HOST_COOLDOWN
    return max(1.0, min(seconds, HOST_COOLDOWN_CAP))


class CoverResult:
    """An image to send, or how long until asking again might help (None: do not)."""

    def __init__(self, data: bytes = b"", media: str = "", retry_after: Optional[float] = None):
        self.data, self.media, self.retry_after = data, media, retry_after

    @property
    def found(self) -> bool:
        return bool(self.data)


async def _download(url: str) -> tuple[Optional[bytes], str, float]:
    """(image bytes or None, failure status, seconds to remember the failure)."""
    try:
        async with public_http_client(timeout=FETCH_TIMEOUT, follow_redirects=True,
                                      max_redirects=MAX_REDIRECTS, headers=FETCH_HEADERS) as client:
            async with client.stream("GET", url) as res:
                if res.status_code == 429:
                    return None, "429", _retry_after(res.headers.get("retry-after"))
                if res.status_code >= 500:
                    return None, str(res.status_code), RETRY_SOON
                if res.status_code != 200:
                    return None, str(res.status_code), RETRY_LATER
                declared = res.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > MAX_BYTES:
                    return None, "too-large", RETRY_LATER
                chunks, size = [], 0
                async for chunk in res.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        return None, "too-large", RETRY_LATER
                    chunks.append(chunk)
    except UnsafeURL:
        return None, "unsafe", RETRY_LATER
    except (httpx.TimeoutException, httpx.TransportError, OSError):
        return None, "unreachable", RETRY_SOON
    except httpx.HTTPError:
        return None, "http-error", RETRY_SOON
    data = b"".join(chunks)
    if not sniff_image(data):
        return None, "not-image", RETRY_LATER
    return data, "", 0.0


async def fetch_cover(raw_url: Optional[str]) -> CoverResult:
    """The cover at `raw_url` from the disk cache, or fetched now and cached."""
    url = cover_address(raw_url)
    if not url:
        return CoverResult()
    key = _key(url)
    cached = await asyncio.to_thread(_read_cached, key)
    if cached:
        return CoverResult(*cached)
    left = await asyncio.to_thread(_read_miss, key)
    if left is not None:
        return CoverResult(retry_after=left if left <= RETRY_SOON else None)

    host = (urlsplit(url).hostname or "").lower()
    limits = _limits.current()
    async with limits.key(key):
        # Another request may have fetched it while this one waited.
        cached = await asyncio.to_thread(_read_cached, key)
        if cached:
            return CoverResult(*cached)
        cooling = _host_cooldown.get(host, 0) - time.time()
        if cooling > 0:
            return CoverResult(retry_after=cooling)
        async with limits.overall, limits.host(host):
            data, status, remember = await _download(url)
        if data:
            await asyncio.to_thread(_write_hit, key, data)
            return CoverResult(data, sniff_image(data) or "")
        if status == "429":
            _host_cooldown[host] = time.time() + remember
        logger.info("cover unavailable (%s) for host %s", status, host)
        await asyncio.to_thread(_write_miss, key, status, remember)
        return CoverResult(retry_after=remember if remember <= RETRY_SOON else None)
