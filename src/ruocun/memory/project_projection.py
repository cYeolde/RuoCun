"""Identify memory-derived content while keeping the original conversation archive intact."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from .history_store import HistoryStore
    from .project_store import ProjectMemory
    from .store import MemoryStore

_BLOCK = re.compile(r"\[\[ruocun-memory ([^\s\]]+) ([^\s\]]+)\]\]\n(.*?)\n\[\[/ruocun-memory\]\]", re.S)
_OPEN_BLOCK = re.compile(r"\[\[ruocun-memory ([^\s\]]+) ([^\s\]]+)\]\]")
_DERIVED = re.compile(r"\[\[ruocun-derived ([^\s\]]+)\]\]\n(.*?)\n\[\[/ruocun-derived\]\]", re.S)
_OPEN_DERIVED = re.compile(r"\[\[ruocun-derived ([^\s\]]+)\]\]")
_HISTORY_REFS = "ruocun_history_refs"
_WITHDRAWN = "（先前读取的记忆已失效）"
_CHANGED_SOURCE = "（本次发送前复核：来源已变，需核对当前文件。）"
_STALE_SOURCE = "（来源已过期或无法核实，旧证据已略去。）"


def _refs(encoded: str) -> tuple[tuple[str, str], ...]:
    return tuple((unquote(i), unquote(v)) for part in encoded.split(",") for i, _, v in [part.partition("@")])


def _message_history_refs(message: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    values = message.get(_HISTORY_REFS)
    if message.get("role") not in {"assistant", "tool"} or not isinstance(values, list):
        return ()
    return tuple((item[0], item[1]) for item in values if isinstance(item, list) and len(item) == 2
                 and isinstance(item[0], str) and item[0].startswith("hr-") and isinstance(item[1], str))


def memory_versions(messages: Iterable[dict[str, Any]]) -> tuple[tuple[str, str], ...]:
    refs: dict[tuple[str, str], None] = {}
    for message in messages:
        refs.update(dict.fromkeys(_message_history_refs(message)))
        value = message.get("content")
        if message.get("role") not in {"system", "tool"} or not isinstance(value, str) or "[[ruocun-" not in value:
            continue
        for match in _BLOCK.finditer(value):
            refs[unquote(match[1]), unquote(match[2])] = None
        for match in _DERIVED.finditer(value):
            refs.update(dict.fromkeys(_refs(match[1])))
        # 工具结果可能裁掉结束标记。受保护的半段仍有来源，不能作为新原文入库。
        for match in _OPEN_BLOCK.finditer(value):
            identity = unquote(match[1])
            if identity.startswith("hr-"):
                refs[identity, unquote(match[2])] = None
        for match in _OPEN_DERIVED.finditer(value):
            refs.update(dict.fromkeys(ref for ref in _refs(match[1]) if ref[0].startswith("hr-")))
    return tuple(refs)


def _history_version(superseded_by: str | None) -> str:
    return "1" if superseded_by is None else sha256(superseded_by.encode("utf-8")).hexdigest()


def mark_history(ref: str, text: str, *, superseded_by: str | None = None) -> str:
    return mark_memory(ref, _history_version(superseded_by), text)


def _history_permitted(history: HistoryStore, ref: str, version: str) -> bool:
    import sqlite3

    try:
        row = history.read(ref, context=0)
    except (OSError, ValueError, sqlite3.Error):
        return False
    return row is not None and version == _history_version(row.superseded_by)


def history_refs(messages: Iterable[dict[str, Any]], *, project: ProjectMemory | None = None) -> list[list[str]]:
    """提取派生消息应沿用的历史引用，可按发送时的工作区权限筛选。"""
    refs = [(identity, version) for identity, version in memory_versions(messages) if identity.startswith("hr-")]
    if project is not None and refs:
        from .history_store import HistoryStore

        history = HistoryStore(project)
        refs = [(identity, version) for identity, version in refs if _history_permitted(history, identity, version)]
    return [list(ref) for ref in refs]


def mark_derived(text: str, versions: Iterable[tuple[str, str]]) -> str:
    refs = ",".join(f"{quote(i, safe='')}@{quote(v, safe='')}" for i, v in dict.fromkeys(versions))
    if not refs:
        return text
    body = text.replace("[[ruocun-", "［[ruocun-").replace("[[/ruocun-", "［[/ruocun-")
    return f"[[ruocun-derived {refs}]]\n{body}\n[[/ruocun-derived]]"


def mark_memory(identity: str, version: str, text: str) -> str:
    opening = f"[[ruocun-memory {quote(identity, safe='')} {quote(str(version), safe='')}]]"
    body = text.replace("[[ruocun-", "［[ruocun-").replace("[[/ruocun-", "［[/ruocun-")
    return f"{opening}\n{body}\n[[/ruocun-memory]]"


def filter_projection(messages: list[dict[str, Any]], permitted: Callable[[str, str], bool | str]) -> list[dict[str, Any]]:
    """Create a request-only view; never rewrite the original archive or tool protocol."""
    result = []
    withdrawn_calls: set[str] = set()
    for message in messages:
        role = message.get("role")
        calls = message.get("tool_calls")
        call_ids = {call["id"] for call in calls if isinstance(call, dict) and isinstance(call.get("id"), str)} \
            if role == "assistant" and isinstance(calls, list) else set()
        withdrawn_calls.difference_update(call_ids)
        value = message.get("content")
        if role in {"system", "tool"} and isinstance(value, str) and "[[ruocun-" in value:
            def keep(match: re.Match[str]) -> str:
                state = permitted(unquote(match[1]), unquote(match[2]))
                return visible_body(match[3], [state])
            def keep_derived(match: re.Match[str]) -> str:
                return visible_body(match[2], [permitted(i, v) for i, v in _refs(match[1])])
            value = _DERIVED.sub(keep_derived, _BLOCK.sub(keep, value))
            # A tool result cut at its output limit can end inside the protected block.
            value = re.sub(r"\[\[ruocun-(?:memory|derived) [\s\S]*$", _WITHDRAWN, value)
            message = {**message, "content": value}
        refs = _message_history_refs(message)
        withdrawn = any(permitted(identity, version) is False for identity, version in refs)
        if _HISTORY_REFS in message:
            message = {key: content for key, content in message.items() if key != _HISTORY_REFS}
        call_id = message.get("tool_call_id") if role == "tool" else None
        if isinstance(call_id, str) and call_id in withdrawn_calls:
            withdrawn = True
            withdrawn_calls.discard(call_id)
        if withdrawn:
            withdrawn_calls.update(call_ids)
            message = _withdraw_message(message)
        result.append(message)
    return result


def _withdraw_message(message: dict[str, Any]) -> dict[str, Any]:
    safe = {**message, "content": _WITHDRAWN}
    for key in ("reasoningContent", "reasoning_content"):
        if key in safe:
            safe[key] = _WITHDRAWN
    for key in ("reasoning_details", "responseItems", "imageData"):
        safe.pop(key, None)
    if isinstance(safe.get("tool_calls"), list):
        safe["tool_calls"] = [
            {**call, "function": {**call["function"], "arguments": "{}"}}
            if isinstance(call, dict) and isinstance(call.get("function"), dict) else call
            for call in safe["tool_calls"]
        ]
    return safe


def visible_body(body: str, states: list[bool | str]) -> str:
    if False in states:
        return _WITHDRAWN
    if _STALE_SOURCE in states:
        return _STALE_SOURCE
    warnings = dict.fromkeys(state for state in states if isinstance(state, str))
    if warnings:
        return "\n".join([*warnings, body])
    return body


def workspace_view(store: MemoryStore, project: ProjectMemory, messages: list[dict[str, Any]], *,
                   enabled: bool = True, allow_history: bool = True) -> list[dict[str, Any]]:
    """在请求边界核对引用。权限不明则移除，来源变更不改变原归档。"""
    if not enabled:
        return filter_projection(messages, lambda _id, _ver: False)
    versions = memory_versions(messages)
    permissions: dict[tuple[str, str], bool | str] = {}
    markdown = {ref for ref in versions if not ref[0].startswith(("pm-", "hr-"))}
    for key, state in store.projectionStates(markdown).items():
        permissions[key] = _CHANGED_SOURCE if state == "changed" else _STALE_SOURCE if state == "stale" else True
    for identity in dict.fromkeys(i for i, _ in versions if i.startswith("pm-")):
        row = project.get(identity)
        if row is None:
            continue
        source_state = row.source_status()
        key = row.id, str(row.version)
        permissions[key] = (_CHANGED_SOURCE if source_state == "来源已变" else _STALE_SOURCE
                            if source_state == "来源无法核实" else True)
    historical = [(identity, version) for identity, version in versions if identity.startswith("hr-")]
    if historical and allow_history:
        from .history_store import HistoryStore

        history = HistoryStore(project)
        permissions.update({ref: _history_permitted(history, *ref) for ref in historical})
    return filter_projection(messages, lambda identity, version: permissions.get((identity, version), False))
