"""Refresh generated memory views without deleting raw conversation evidence."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Protocol

from ..client.types import ChatMessage
from ..session.contract import ArchiveDerivation, ArchiveRewrite
from ..session.session import Session


class MemoryContextJournal(Protocol):
    async def replace_context(self, session: Session, messages: list[ChatMessage], *, reset_prompt: bool = True) -> None: ...


async def refreshMemoryContext(journal: MemoryContextJournal, session: Session, system: str) -> None:
    # Prefix replacement is an explicit instruction refresh, not compaction.
    # Conversation rejects changed prefixes when reset_prompt=True.
    messages = refreshMemoryView(session.messages, system)
    dedicated = getattr(journal, "refresh_memory_context", None)
    compact = getattr(journal, "compact_context", None)
    if dedicated is not None:
        await dedicated(session, messages)
    elif compact is not None:
        await compact(session, messages, rewrite=memoryRewrite(session.messages, messages))
    else:
        await journal.replace_context(session, messages, reset_prompt=False)
    session.lastPromptTokens = None
    session.lastSentLength = 0


def memoryRewrite(original: list[ChatMessage], messages: list[ChatMessage]) -> ArchiveRewrite:
    if len(original) != len(messages):
        raise ValueError("Memory refresh must preserve message positions")
    mapping: list[int | None] = []
    derived = []
    for index, (before, after) in enumerate(zip(original, messages, strict=True)):
        if before == after:
            mapping.append(index)
        else:
            mapping.append(None)
            if after.get("role") != "system":
                key = hashlib.sha256(json.dumps([index, before, after], sort_keys=True).encode()).hexdigest()[:40]
                derived.append(ArchiveDerivation("memory-view-" + key, "prune", index, (index,),
                                                "memory refresh; original receipt retained"))
    return ArchiveRewrite("prefix", tuple(copy.deepcopy(original)), tuple(mapping), tuple(derived),
                          "memory lifecycle view refresh")


def invalidateMemorySection(system: str) -> str:
    return re.sub(r"<ruocun-memory>.*?</ruocun-memory>",
                  "<ruocun-memory>记忆已变化，请使用 MemoryRead 重新读取。</ruocun-memory>", system, flags=re.S)


def refreshMemoryView(messages: list[ChatMessage], system: str) -> list[ChatMessage]:
    result = copy.deepcopy(messages)
    result[0] = {"role": "system", "content": system}
    memory_calls = {call.get("id") for message in result if message.get("role") == "assistant"
                    for call in message.get("tool_calls", []) if call.get("function", {}).get("name") == "MemoryRead"}
    for message in result[1:]:
        content = message.get("content")
        if message.get("role") == "system" and isinstance(content, str):
            for marker in ("[任务相关历史记忆 · 仅供核对]", "[旧错检查 · 当前任务]"):
                content = content.partition(marker)[0]
            message["content"] = content
        elif message.get("role") == "tool" and message.get("tool_call_id") in memory_calls:
            message["content"] = "[记忆视图已更新或忘记；请重新使用 MemoryRead 查询当前可用内容。原始回执仅供历史审计。]"
    return result

