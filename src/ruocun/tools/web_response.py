"""识别网页来源明确返回的访问限制。"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

if TYPE_CHECKING:
    import httpx

    from .web_network import FetchImpl


class _VerificationForm(HTMLParser):
    def __init__(self, url: str) -> None:
        super().__init__()
        self.is_interstitial = urlsplit(url).path.startswith("/sorry/")
        self.captcha_form = False
        self.found = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "form":
            form_id = (fields.get("id") or "").lower()
            if form_id == "challenge-form":
                self.found = True
            self.captcha_form = form_id == "captcha-form" and (
                self.is_interstitial or "/sorry/" in (fields.get("action") or ""))
        elif self.captcha_form and "g-recaptcha" in (fields.get("class") or "").split():
            self.found = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.captcha_form = False

def verificationRequired(response: httpx.Response) -> bool:
    if any(response.headers.get(key, "").lower() == "challenge"
           for key in ("cf-mitigated", "x-vercel-mitigated")):
        return True
    body = response.text
    if not any(marker in body.lower() for marker in ("challenge-form", "captcha-form")):
        return False
    form = _VerificationForm(responseUrl(response, ""))
    form.feed(body)
    return form.found


def responseUrl(response: httpx.Response, fallback: str) -> str:
    try:
        return str(response.url)
    except RuntimeError:
        # FetchImpl 也支持没有绑定网络请求的合成响应。
        return fallback


@dataclass(frozen=True)
class SourceRestriction:
    url: str
    status: int
    verification: bool
    until: float | None = None

    def describe(self, lang: str) -> str:
        source = urlsplit(self.url).netloc
        if self.until is not None:
            seconds = max(0, math.ceil(self.until - time.time()))
            if self.verification:
                label = (f"Source requires verification and is rate limited ({seconds}s)" if lang == "en"
                         else f"来源要求人机验证并限流（等待 {seconds} 秒）")
            else:
                label = f"Source rate limited, retry in {seconds}s" if lang == "en" else f"来源限流，{seconds} 秒后可重试"
        elif self.verification:
            label = "Source requires verification" if lang == "en" else "来源要求人机验证"
        else:
            label = "Source denied access" if lang == "en" else "来源拒绝访问"
        return f"Error: {label} ({source}, HTTP {self.status})"


def _retry_time(value: str) -> float:
    now = time.time()
    value = value.strip()
    if value.isascii() and value.isdigit() and len(value) <= 12:
        return now + int(value)
    try:
        return max(now, parsedate_to_datetime(value).timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        return now + 60


def _origin(url: str) -> str:
    parts = urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{parts.scheme}://{parts.hostname}:{port}"


class WebAccess:
    """本轮内同一来源的拒绝只请求一次，429 的等待期跨用户轮保留。"""

    def __init__(self) -> None:
        self._denied: dict[str, SourceRestriction] = {}
        self._limited: dict[str, SourceRestriction] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def next_turn(self) -> WebAccess:
        next_access = WebAccess()
        now = time.time()
        for origin, denial in list(self._limited.items()):
            if denial.until is not None and denial.until <= now:
                del self._limited[origin]
        next_access._limited = self._limited
        next_access._locks = self._locks
        return next_access

    async def request(self, url: str, fetch: FetchImpl, *, signal: threading.Event,
                      headers: Mapping[str, str] | None = None) -> httpx.Response | SourceRestriction:
        origin = _origin(url)
        lock = self._locks.setdefault(origin, asyncio.Lock())
        async with lock:
            link_key = "link:" + url
            for key in (origin, link_key):
                limited = self._limited.get(key)
                if limited and limited.until is not None and limited.until > time.time():
                    return limited
                if key in self._denied:
                    return self._denied[key]
            if signal.is_set():
                raise InterruptedError("用户已取消")
            response = await fetch(url, headers=headers, signal=signal)
            status = response.status_code
            verification = verificationRequired(response)
            if status not in (403, 429) and not verification:
                return response
            final = responseUrl(response, url)
            until = _retry_time(response.headers.get("retry-after", "")) if status == 429 else None
            reason = SourceRestriction(final, status, verification, until)
            final_origin = _origin(final)
            keys = (final_origin,) if final_origin == origin else (final_origin, link_key)
            for key in keys:
                if status == 429:
                    self._limited[key] = reason
                if verification or status == 403:
                    self._denied[key] = reason
            return reason
