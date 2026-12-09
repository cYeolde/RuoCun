"""依据请求方提供的缓存用量和前缀信息诊断缓存变化。

诊断记录独立于会话读写，观测文件写入失败时主任务继续。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable, Mapping
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal, NotRequired, Protocol, TypedDict
from urllib.parse import urlsplit

from ..client.types import Usage
from ..config.compat import resolve_env
from .turn_usage import cache_counts


class CacheAuditInput(TypedDict):
    agent: Literal["main", "sub", "fork", "bg", "classifier", "summary", "distill", "fetch-extract"]
    subId: NotRequired[str]
    depth: int
    turn: int
    model: str
    usage: Usage
    sys: str
    tools: str
    tail: str
    msgs: NotRequired[str]
    route: NotRequired[str]
    options: NotRequired[str]
    wireSource: NotRequired[str]


class CacheAuditDelta(TypedDict):
    fromLen: int
    toLen: int
    firstDiffAt: int
    sample: str


class CacheAuditEvent(TypedDict):
    agent: str
    subId: NotRequired[str]
    depth: int
    turn: int
    model: str
    prompt: int
    hit: int | None
    miss: int | None
    completion: int
    ratio: float | None
    cache_usage_known: NotRequired[bool]
    wireSource: NotRequired[str]
    fp: dict[str, str]
    changed: list[str]
    delta: NotRequired[dict[str, CacheAuditDelta]]
    ts: NotRequired[int]


class CacheAuditSink(Protocol):
    def record(self, inp: CacheAuditInput) -> None: ...


def _utf16(text: str) -> bytes:
    return text.encode("utf-16-le", errors="surrogatepass")


def _cheapHash(text: str) -> str:
    value = 5381
    raw = _utf16(text)
    for index in range(0, len(raw), 2):
        code = raw[index] | raw[index + 1] << 8
        value = (value * 33 + code) & 0xffffffff
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    result = ""
    while value:
        value, remainder = divmod(value, 36)
        result = digits[remainder] + result
    return result or "0"


def cachePrefixFingerprint(model: str, system: str, tools: str) -> dict[str, str]:
    return {"model": model, "sys": _cheapHash(system), "tools": _cheapHash(tools), "tail": _cheapHash("")}


def cacheWireFields(body: dict[str, Any], route: str, redact: Callable[[str], str]) -> dict[str, str]:
    """对实际已发送的请求分维比较；不记录 HTTP 认证头。"""
    messages = body.get("messages", body.get("input", []))
    first = messages[0] if isinstance(messages, list) and messages else {}
    system = body.get("instructions", first.get("content", "") if isinstance(first, dict) else "")
    def dump(value: Any) -> str:
        return redact(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    options = {key: value for key, value in body.items()
               if key not in {"model", "messages", "input", "instructions", "tools"}}
    parsed = urlsplit(route)
    safe_route = (f"{parsed.scheme}://{parsed.hostname or ''}:{parsed.port or ''}{parsed.path}"
                  + "#" + hashlib.sha256(route.encode()).hexdigest())
    return {"model": str(body.get("model", "")), "sys": dump(system),
            "tools": dump(body.get("tools", [])), "msgs": dump(messages), "tail": "",
            "route": redact(safe_route), "options": dump(options), "wireSource": "sent" if route else "body-only"}


def cacheUsage(usage: Usage) -> tuple[int | None, int | None, float | None]:
    prompt = usage.get("prompt_tokens")
    hit = usage.get("prompt_cache_hit_tokens")
    if "prompt_cache_hit_tokens" not in usage:
        details = usage.get("prompt_tokens_details")
        hit = details.get("cached_tokens") if isinstance(details, dict) else None
    if type(hit) is not int or hit < 0:
        return None, None, None
    if type(prompt) is not int or prompt <= 0:
        return hit, None, None
    if hit > prompt:
        return None, None, None
    return hit, prompt - hit, hit / prompt


class Divergence(TypedDict):
    firstDiffAt: int
    sample: str


def divergence(a: str, b: str) -> Divergence:
    """返回首个 UTF-16 分歧位置以及新字符串样本，便于按相同偏移口径定位原因。"""
    left, right = _utf16(a), _utf16(b)
    index = 0
    while index < min(len(left), len(right)) and left[index:index + 2] == right[index:index + 2]:
        index += 2
    return {"firstDiffAt": index // 2,
            "sample": right[index:index + 240].decode("utf-16-le", errors="surrogatepass")}


class _Sink:
    def __init__(self, directory: Path) -> None:
        self.file = directory / "cache.jsonl"
        self.previous: dict[str, dict[str, str]] = {}
        self.lastMainMsgs = ""
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    def record(self, inp: CacheAuditInput) -> None:
        key = f"{inp['agent']}:{inp.get('subId', '')}:{inp['depth']}"
        current = {"model": inp["model"], "sys": inp["sys"], "tools": inp["tools"], "tail": inp["tail"],
                   "msgs": inp.get("msgs", ""), "route": inp.get("route", ""), "options": inp.get("options", "")}
        previous = self.previous.get(key)
        changed: list[str] = []
        delta: dict[str, CacheAuditDelta] = {}
        if previous is not None:
            for dimension in current:
                if current[dimension] != previous[dimension]:
                    changed.append(dimension)
                    if dimension != "model":
                        difference = divergence(previous[dimension], current[dimension])
                        delta[dimension] = {
                            "fromLen": len(_utf16(previous[dimension])) // 2,
                            "toLen": len(_utf16(current[dimension])) // 2,
                            "firstDiffAt": difference["firstDiffAt"], "sample": difference["sample"],
                        }
        self.previous[key] = current
        messages = inp.get("msgs", "")
        if inp["agent"] == "main" and messages:
            self.lastMainMsgs = messages
        if inp["agent"] == "distill" and messages and self.lastMainMsgs:
            difference = divergence(self.lastMainMsgs, messages)
            delta["vsMain"] = {
                "fromLen": len(_utf16(self.lastMainMsgs)) // 2, "toLen": len(_utf16(messages)) // 2,
                "firstDiffAt": difference["firstDiffAt"], "sample": difference["sample"],
            }
        usage = inp["usage"]
        prompt = usage.get("prompt_tokens", 0)
        known = cache_counts(usage)
        hit, miss = (known[0], known[1] - known[0]) if known is not None else (None, None)
        ratio = known[0] / known[1] if known and known[1] else None
        event: CacheAuditEvent = {
            "agent": inp["agent"], "depth": inp["depth"], "turn": inp["turn"], "model": inp["model"],
            "prompt": prompt, "hit": hit, "miss": miss,
            "completion": usage.get("completion_tokens", 0), "ratio": ratio,
            "cache_usage_known": hit is not None, "wireSource": inp.get("wireSource", "unavailable"),
            "fp": {key: _cheapHash(value) for key, value in current.items()},
            "changed": changed, "ts": int(time.time() * 1000),
        }
        event["fp"]["msgs"] = _cheapHash(inp.get("msgs", ""))
        if inp.get("subId"):
            event["subId"] = inp["subId"]
        if delta:
            event["delta"] = delta
        try:
            with self.file.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, separators=(",", ":")) + "\n")
        except OSError:
            pass


class _Noop:
    def record(self, inp: CacheAuditInput) -> None:
        pass


_NOOP = _Noop()


def createCacheAuditSink(
    sessionDir: str | Path, env: Mapping[str, str] | None = None,
) -> CacheAuditSink:
    values = os.environ if env is None else env
    specific = resolve_env("CACHE_AUDIT", values)
    if specific == "0" or (specific != "1" and resolve_env("AUDIT", values) == "0"):
        return _NOOP
    return _Sink(Path(sessionDir))


def _fixed(number: float, digits: int) -> str:
    amount = Decimal.from_float(float(number)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f"{amount:.{digits}f}"


def formatCacheReport(events: list[CacheAuditEvent], ttlMs: float = 5 * 60 * 1000) -> str:
    """将逐轮用量、前缀差异和空闲时间整理为面向用户的缓存诊断。"""
    if not events:
        return "缓存审计为空。"
    rows: list[str] = []
    previous_ts: dict[str, int] = {}
    for event in events:
        sub_id = f"#{event['subId']}" if event.get("subId") else ""
        who = "main" if event["agent"] == "main" else f"{event['agent']}{sub_id}@{event['depth']}"
        known = event.get("cache_usage_known") is True
        ratio = event.get("ratio") if known else None
        percent = _fixed(ratio * 100, 0).rjust(3) + "%" if ratio is not None else "未知"
        changed = event.get("changed", [])
        timestamp = event.get("ts", 0)
        key = f"{event['agent']}:{event.get('subId', '')}:{event['depth']}"
        prior = previous_ts.get(key, 0)
        idle = timestamp - prior if prior else 0
        flag = ""
        if changed:
            flag = f"⚠ 破:{'/'.join(changed)}"
        elif (ratio is not None and ratio < .3 and event["prompt"] >= 4000
              and idle > ttlMs and event.get("wireSource") == "sent"):
            flag = f"· 疑似缓存失效(同执行空闲{_fixed(idle / 60000, 1)}min；未获服务端原因确认)"
        rows.append(f"  t{event['turn']} {who.ljust(12)} {str(event['prompt']).rjust(7)}tok 命中{percent} {flag}")
        previous_ts[key] = timestamp
    measured = [event for event in events if event.get("cache_usage_known") is True
                and event.get("ratio") is not None and event["prompt"] > 0]
    measured_prompt = sum(event["prompt"] for event in measured)
    measured_hit = sum(event["hit"] or 0 for event in measured)
    aggregate = (_fixed(measured_hit / measured_prompt * 100, 2) + "%" if measured_prompt else "未知")
    return (f"缓存审计(记录 {len(events)}):\n" + "\n".join(rows)
            + f"\n已确认用量的加权命中率：{aggregate}（覆盖 {len(measured)}/{len(events)} 条，未知项不计入）"
            + "\n(⚠破=本地输入维变化；未知=用量未确认或旧日志缺可用性标记。疑似失效仅为线索，还需核对路由、请求与服务状态。)")
