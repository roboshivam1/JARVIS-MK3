# =============================================================================
# src/jarvis/core/hud/fetch.py - the HUD's two trips to the internet
# =============================================================================
#
# Places: map pins given by name are looked up on OpenStreetMap's free
# Nominatim service - once per name, cached forever (found or not), at
# most one request a second, with an honest User-Agent, as its usage
# policy asks.
#
# Pictures: an image JARVIS found on the web is fetched HERE, not by the
# owner's browser, so a random site never sees the owner's device. The
# server refuses anything that is not a public address - otherwise
# "show this picture" would be a way to make the Core fetch its own
# private ports or the tailnet - follows at most three redirects, checks
# each one the same way, and only passes on real raster images (no SVG,
# which can carry script) up to 6 MB.
# =============================================================================

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from urllib.parse import urljoin, urlparse

import httpx

from jarvis.core.db.repos.hud import HudRepo

USER_AGENT = "JARVIS-MK3/1.0 (personal assistant HUD; low volume)"
_NOMINATIM = "https://nominatim.openstreetmap.org/search"
_IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp", "image/avif")
MAX_IMAGE_BYTES = 6_000_000


class FetchRefused(Exception):
    """A fetch that will not be made; the message says why."""


class Places:
    def __init__(self, repo: HudRepo, client: httpx.AsyncClient | None = None) -> None:
        self._repo = repo
        self._client = client
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def find(self, name: str) -> tuple[float, float, str] | None:
        query = " ".join(name.lower().split())
        cached = await self._repo.place(query)
        if cached is not None:
            if cached["lat"] is None:
                return None
            return cached["lat"], cached["lon"], cached["label"] or name
        async with self._lock:
            wait = 1.1 - (time.monotonic() - self._last)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                client = self._client or httpx.AsyncClient(timeout=10)
                try:
                    response = await client.get(_NOMINATIM, params={
                        "q": name, "format": "jsonv2", "limit": 1},
                        headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
                finally:
                    if self._client is None:
                        await client.aclose()
                results = response.json() if response.status_code == 200 else None
            except (httpx.HTTPError, ValueError):
                return None                      # not cached: try again next time
            finally:
                self._last = time.monotonic()
        if not results:
            await self._repo.save_place(query, None, None, None)
            return None
        top = results[0]
        lat, lon = float(top["lat"]), float(top["lon"])
        label = str(top.get("display_name", name)).split(",")[0]
        await self._repo.save_place(query, lat, lon, label)
        return lat, lon, label


def _public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if (address.is_private or address.is_loopback or address.is_link_local
                or address.is_multicast or address.is_reserved or address.is_unspecified
                or address in ipaddress.ip_network("100.64.0.0/10")):
            return False
    return True


async def fetch_image(url: str, client: httpx.AsyncClient | None = None,
                      public: "object" = _public) -> tuple[bytes, str]:
    """(bytes, content type) of a public web image, or FetchRefused."""
    own = client is None
    client = client or httpx.AsyncClient(timeout=10, follow_redirects=False)
    try:
        for _ in range(4):
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise FetchRefused("not an http(s) link")
            if not await asyncio.to_thread(public, parsed.hostname):  # type: ignore[arg-type]
                raise FetchRefused("not a public address")
            async with client.stream("GET", url, headers={"User-Agent": USER_AGENT}) as r:
                if r.status_code in (301, 302, 303, 307, 308) and "location" in r.headers:
                    url = urljoin(url, r.headers["location"])
                    continue
                if r.status_code != 200:
                    raise FetchRefused(f"the site answered {r.status_code}")
                kind = r.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind not in _IMAGE_TYPES:
                    raise FetchRefused(f"not a picture ({kind or 'unknown type'})")
                data = bytearray()
                async for chunk in r.aiter_bytes():
                    data += chunk
                    if len(data) > MAX_IMAGE_BYTES:
                        raise FetchRefused("picture larger than 6 MB")
                return bytes(data), kind
        raise FetchRefused("too many redirects")
    except httpx.HTTPError as exc:
        raise FetchRefused(f"could not fetch: {type(exc).__name__}") from None
    finally:
        if own:
            await client.aclose()
