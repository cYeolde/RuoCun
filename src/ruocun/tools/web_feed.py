"""读取 RSS 和 Atom 的文章标题、可打开的链接及发布日期。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from .web_page import articleUrl

_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
_FEED_ROOT = re.compile(rb"<(?:[\w.-]+:)?(?:rss|rdf|feed)\b", re.I)


@dataclass(frozen=True)
class Article:
    title: str
    url: str
    date: str

    def render(self) -> str:
        return f"{self.title}\n{self.url}" + (f"\n{self.date}" if self.date else "")


@dataclass(frozen=True)
class Feed:
    kind: str
    articles: list[Article]

    def render_within(self, maximum: int) -> tuple[str, int]:
        parts: list[str] = []
        for article in self.articles:
            entry = article.render()
            size = len(entry.encode("utf-16-le")) // 2 + (2 if parts else 0)
            if size > maximum:
                break
            maximum -= size
            parts.append(entry)
        return "\n\n".join(parts), len(parts)


def _text(element: ET.Element, *names: str) -> str:
    for name in names:
        child = element.find("{*}" + name)
        if child is not None:
            return " ".join("".join(child.itertext()).split())
    return ""


def parseFeed(raw: bytes, base_url: str, content_type: str) -> Feed | None:
    declared = any(media in content_type.lower() for media in ("rss+xml", "atom+xml", "rdf+xml"))
    if not declared and not _FEED_ROOT.search(raw[:4096]):
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        if declared:
            raise ValueError("invalid_feed") from None
        return None
    root_name = root.tag.rsplit("}", 1)[-1].lower()
    if root_name not in {"rss", "rdf", "feed"}:
        if declared:
            raise ValueError("invalid_feed")
        return None
    atom = root_name == "feed"
    base = urljoin(base_url, root.get(_XML_BASE, ""))
    container = root.find("{*}channel") if root_name == "rss" else root
    articles: list[Article] = []
    if container is None:
        raise ValueError("invalid_feed")
    base = urljoin(base, container.get(_XML_BASE, "")) if container is not root else base
    seen: set[str] = set()
    for entry in container.findall("{*}entry" if atom else "{*}item"):
        entry_base = urljoin(base, entry.get(_XML_BASE, ""))
        title = _text(entry, "title")
        url = ""
        for link in entry.findall("{*}link"):
            if link.get("rel", "alternate") != "alternate":
                continue
            address = link.get("href") if atom else link.text
            url = articleUrl(urljoin(entry_base, link.get(_XML_BASE, "")), address or "")
            if url:
                break
        if title and url and url not in seen:
            seen.add(url)
            articles.append(Article(title, url, _text(entry, "published", "pubDate", "updated", "date")))
    return Feed("Atom" if atom else "RSS", articles)
