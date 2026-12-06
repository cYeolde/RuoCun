"""核对记忆的有效期及其对应源码文件。读取源码和计算摘要在线程中完成，避免阻塞会话循环。"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Literal

from ..tools.paths import resolveInWorkspace
from .identity import checkoutRoot
from .types import Memory

Verdict = Literal["ok", "changed", "stale", "unchecked", "unsupported"]
# 反思产生的证据标签也会记录在来源字段。只有文件来源需要读取路径。
_NON_FILE_SOURCES = frozenset({"user_stated", "inferred"})


def _sourcePath(workspaceRoot: Path, source: str) -> Path:
    if "://" in source or source.startswith(("mailto:", "data:")):
        raise ValueError("Only local source files support fingerprints")
    return Path(resolveInWorkspace(str(checkoutRoot(workspaceRoot)), source.partition("#")[0]))


def _fileHash(file: Path) -> str:
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()[:16]


def _validate(memory: Memory, workspaceRoot: Path, today: str) -> Verdict:
    if memory.status != "active" or memory.validUntil and memory.validUntil < today:
        return "stale"
    sources = {item.path: item.digest for item in memory.fingerprints}
    if memory.source and memory.source not in _NON_FILE_SOURCES:
        sources.setdefault(memory.source, memory.sourceHash or "")
    if not sources:
        return "unchecked"
    unchecked = unsupported = changed = False
    for source, expected in sources.items():
        try:
            file = _sourcePath(workspaceRoot, source)
        except ValueError:
            unsupported = True
            continue
        try:
            digest = _fileHash(file)
        except OSError:
            return "stale"
        unchecked |= not bool(expected)
        changed |= bool(expected) and digest != expected
    return "changed" if changed else "unsupported" if unsupported else "unchecked" if unchecked else "ok"


async def validateMemory(memory: Memory, workspaceRoot: Path, today: str) -> Verdict:
    return await asyncio.to_thread(_validate, memory, workspaceRoot, today)


def _sourceHash(workspaceRoot: Path, source: str) -> str | None:
    if source in _NON_FILE_SOURCES:
        return None
    try:
        return _fileHash(_sourcePath(workspaceRoot, source))
    except (OSError, ValueError):
        return None


async def hashMemorySource(workspaceRoot: Path, source: str) -> str | None:
    return await asyncio.to_thread(_sourceHash, workspaceRoot, source)
