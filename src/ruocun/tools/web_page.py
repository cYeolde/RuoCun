"""从网页保留正文和可引用的 HTTP 链接。"""

from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit


def articleUrl(base: str, href: str) -> str:
    href = href.strip()
    if not href or href.startswith("#"):
        return ""
    try:
        url = urljoin(base, href)
        parts = urlsplit(url)
        return url if parts.scheme in {"http", "https"} and parts.hostname else ""
    except ValueError:
        return ""


class _ReadablePage(HTMLParser):
    def __init__(self, base: str) -> None:
        super().__init__()
        self.base = base
        self.has_document_base = False
        self.parts: list[str] = []
        self.targets: list[tuple[int, str]] = []
        self.hidden = ""
        self.link = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden:
            return
        if tag in {"script", "style", "template"}:
            self.hidden = tag
        elif tag == "base" and not self.has_document_base:
            document_base = articleUrl(self.base, dict(attrs).get("href") or "")
            if document_base:
                self.base = document_base
                self.has_document_base = True
        elif tag == "a":
            self.link = dict(attrs).get("href") or ""
        elif tag in {"p", "div", "br", "li", "section", "article", "td", "th"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden:
                self.hidden = ""
            return
        if tag == "a" and self.link:
            self.targets.append((len(self.parts), self.link))
            self.parts.append(" ")
            self.link = ""
        elif tag in {"p", "div", "li", "section", "article", "td", "th", "h1", "h2", "h3", "h4"}:
            self.parts.append(" ")


def htmlToText(html: str, base: str = "") -> str:
    parser = _ReadablePage(base)
    parser.feed(html)
    parser.close()
    for index, href in parser.targets:
        if target := articleUrl(parser.base, href):
            parser.parts[index] = f" ({target}) "
    return " ".join("".join(parser.parts).split())
