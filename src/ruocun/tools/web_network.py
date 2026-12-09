"""为网页工具提供异步 HTTP 读取入口，按整次请求控制超时。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from typing import Protocol

import httpx

from .ssrf import blockedUrlReason, normalizeHttpUrl, publicPeers


class FetchImpl(Protocol):
    async def __call__(self, url: str, *, headers: Mapping[str, str] | None = None,
                       signal: threading.Event | None = None) -> httpx.Response: ...


async def fetchWeb(url: str, *, headers: Mapping[str, str] | None = None,
                   signal: threading.Event | None = None) -> httpx.Response:
    """发出一次 GET 请求并读取响应正文，整个请求最多等待 30 秒。"""
    async def request() -> httpx.Response:
        target = httpx.URL(normalizeHttpUrl(url))
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            for _ in range(8):
                reason = blockedUrlReason(str(target))
                if reason or target.userinfo:
                    raise ValueError(reason or "公开网页读取不传递登录材料。")
                peers = await asyncio.to_thread(publicPeers, target.host, target.port or (443 if target.scheme == "https" else 80))
                # 固定本次连接的 IP，同时保留站点的 HTTP Host 与证书校验名。
                public = httpx.Request("GET", target, headers=headers)
                for index, peer in enumerate(peers):
                    pinned = httpx.Request("GET", target.copy_with(host=peer), headers=public.headers,
                                           extensions={"sni_hostname": target.raw_host.decode("ascii")})
                    try:
                        response = await client.send(pinned)
                        break
                    except httpx.ConnectError:
                        if index == len(peers) - 1:
                            raise
                response.request = public
                if not response.has_redirect_location:
                    return response
                next_url = target.join(response.headers["location"])
                if (next_url.scheme, next_url.host, next_url.port) != (target.scheme, target.host, target.port):
                    raise ValueError("网页重定向到了其他来源，请按新目标单独读取。")
                target = next_url
            raise ValueError("网页重定向次数过多。")

    work = asyncio.create_task(request())
    try:
        async with asyncio.timeout(30):
            while not work.done():
                if signal is not None and signal.is_set():
                    raise InterruptedError("用户已取消")
                await asyncio.wait({work}, timeout=.05)
            return work.result()
    finally:
        if not work.done():
            work.cancel()
        await asyncio.gather(work, return_exceptions=True)
