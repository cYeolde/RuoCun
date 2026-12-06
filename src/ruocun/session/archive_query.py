"""在已绑定的归档范围内搜索，按完整消息或调用组读取。"""
from __future__ import annotations

import json
from typing import Any

from .archive import _display, manifest, record
from .contract import StoreError

MAX_CHARS = 16000


def query_archive(con: Any, session: str, scope: str, request: dict[str, Any]) -> dict[str, Any]:
    action = request.get("action", "list")
    offset, limit = request.get("offset", 0), request.get("limit", 10)
    if action not in {"list", "search", "messages", "groups"}:
        raise StoreError("未知归档查询操作。")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 20:
        raise StoreError("offset 必须非负，limit 为 1–20 个完整项目。")
    state = manifest(con, session)["scopes"].get(scope)
    if state is None:
        raise StoreError("当前执行未登记此归档范围。")
    index = {item["id"]: item for item in state["index"]}
    result: dict[str, Any] = {"scope": scope, "revision": state["revision"], "action": action, "items": []}
    if action in {"list", "search"}:
        query = request.get("query", "")
        if action == "search" and (not isinstance(query, str) or not query.strip() or len(query) > 256):
            raise StoreError("search 需要 1–256 字符的字面关键词。")
        if not isinstance(query, str):
            raise StoreError("query 必须是文字。")
        query = query.casefold()
        position = offset
        while position < min(len(index), offset + 100) and len(result["items"]) < limit:
            item = state["index"][position]
            value = record(con, scope, item["id"], sources=False)
            text = json.dumps(_display(value.get("message", {})), ensure_ascii=False)
            hit = text.casefold().find(query) if action == "search" else 0
            position += 1
            if hit < 0:
                continue
            hit_item = {"id": item["id"], "kind": item["kind"],
                                    "raw_seq": item.get("raw_seq"), "version": item.get("version"),
                                    "excerpt": text[max(0, hit - 60):hit + 240]}
            if len(json.dumps({**result, "items": [*result["items"], hit_item]}, ensure_ascii=False)) > MAX_CHARS - 512:
                position -= 1
                break
            result["items"].append(hit_item)
        result.update(next_offset=position if position < len(index) else None, scanned=position - offset)
        return result
    identity = request.get("id")
    if not isinstance(identity, str) or identity not in index:
        raise StoreError("当前执行范围找不到此归档 ID。")
    originals: dict[tuple[Any, ...], dict[str, Any]] = {}
    def expand(key: str, trail: frozenset[str] = frozenset()) -> None:
        if key in trail or key not in index:
            raise StoreError("归档来源缺失或循环。")
        saved = index[key]
        if saved["kind"] == "raw":
            origin = (saved.get("origin_session"), saved.get("origin_scope", scope), saved["raw_seq"])
            if origin not in originals or saved["version"] > originals[origin]["version"]:
                originals[origin] = saved
        else:
            for source in saved.get("sources", []):
                expand(source, trail | {key})
    raw_group = action == "groups" and index[identity]["kind"] == "raw"
    if raw_group:
        # 从搜索得到一条回包 ID，也能在本范围找到其原调用组。
        for key, item in index.items():
            if item["kind"] == "raw":
                expand(key)
    else:
        expand(identity)
    entries = [{"archive_id": saved["id"], "message": _display(record(con, scope, saved["id"], sources=False)["message"])}
               for saved in sorted(originals.values(), key=lambda value: value["raw_seq"])]
    units: list[dict[str, Any]] = []
    for entry in entries:
        message = entry["message"]
        if action == "groups" and units and units[-1]["missing_call_ids"] and message.get("role") != "assistant":
            unit = units[-1]
            unit["messages"].append(entry)
            call_id = message.get("tool_call_id")
            if message.get("role") == "tool" and call_id in unit["missing_call_ids"]:
                unit["missing_call_ids"].remove(call_id)
        else:
            calls = message.get("tool_calls", []) if message.get("role") == "assistant" else []
            units.append({"messages": [entry], "missing_call_ids": [call["id"] for call in calls]})
    if raw_group:
        target = index[identity]
        target_key = (target.get("origin_session"), target.get("origin_scope", scope), target["raw_seq"])
        chosen = originals[target_key]["id"]
        units = [unit for unit in units if any(entry["archive_id"] == chosen for entry in unit["messages"])]
    for unit in units:
        expected = {call["id"] for entry in unit["messages"] for call in entry["message"].get("tool_calls", [])}
        seen: set[str] = set()
        unmatched = []
        for entry in unit["messages"]:
            message = entry["message"]
            if message.get("role") == "tool":
                call_id = message.get("tool_call_id")
                if call_id not in expected or call_id in seen:
                    unmatched.append(call_id)
                seen.add(call_id)
        unit["unmatched_result_ids"] = unmatched
        unit["complete"] = not unit["missing_call_ids"] and not unmatched
    position = offset
    while position < len(units) and len(result["items"]) < limit:
        unit = units[position]
        if len(json.dumps(unit, ensure_ascii=False)) > MAX_CHARS - 1024:
            unit = {"oversized": True, "archive_ids": [entry["archive_id"] for entry in unit["messages"][:20]],
                    "message_count": len(unit["messages"]),
                    "instruction": "本组超过预算，最多列20个原文ID。可用 messages 模式或 text 字符模式继续读，不能视为已读取。"}
        candidate = {**result, "items": [*result["items"], unit]}
        if len(json.dumps(candidate, ensure_ascii=False)) > MAX_CHARS - 512:
            break
        result["items"].append(unit)
        position += 1
    result.update(id=identity, total=len(units), next_offset=position if position < len(units) else None,
                  offset_unit="groups" if action == "groups" else "messages")
    return result
