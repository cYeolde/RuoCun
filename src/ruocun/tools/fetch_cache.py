"""短期缓存成功读取的网页，保留正文、最终来源与订阅条目。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .web_feed import Feed

TTL_MS = 15 * 60_000
MAX_ENTRIES = 50


@dataclass(frozen=True)
class FetchedPage:
    text: str
    url: str
    status: int
    feed: Feed | None = None


_cache: dict[str, tuple[FetchedPage, float]] = {}


def getCachedPage(url: str, now: float | None = None) -> FetchedPage | None:
    entry = _cache.get(url)
    if entry is None:
        return None
    current = time.time() * 1000 if now is None else now
    if entry[1] <= current:
        del _cache[url]
        return None
    return entry[0]


def getCachedFetch(url: str, now: float | None = None) -> str | None:
    page = getCachedPage(url, now)
    return page.text if page else None


def setCachedFetch(url: str, text: str | FetchedPage, now: float | None = None) -> None:
    if url not in _cache and len(_cache) >= MAX_ENTRIES:
        del _cache[next(iter(_cache))]
    page = FetchedPage(text, url, 200) if isinstance(text, str) else text
    _cache[url] = page, (time.time() * 1000 if now is None else now) + TTL_MS


def clearFetchCache() -> None:
    _cache.clear()
