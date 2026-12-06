"""为内置文件写入保存可核对的目标状态，并在恢复时只读核对。"""

from __future__ import annotations

import codecs
import hashlib
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, Literal

from ..permissions.engine import credentialFile
from .paths import (
    atomicWrite,
    checkReadBaseline,
    classifyPath,
    fileLock,
    refreshReadBaseline,
    runFileIO,
)
from .types import ToolContext, ToolRejected

_MAX_VERIFY_BYTES = 64 * 1024 * 1024
_Identity = tuple[int, int]
FileRecoveryEvidence = dict[str, Any]


@dataclass(frozen=True)
class FileRecoveryObservation:
    status: Literal["target_satisfied", "precondition_matches", "conflict", "unverifiable"]
    reason: str
    current_sha256: str | None = None


@dataclass(frozen=True)
class PreparedFileWrite:
    content: str
    result: str
    source_sha256: str | None = None
    expect_missing: bool = False


@dataclass(frozen=True)
class _FolderAndFile:
    directories: tuple[_Identity, ...]
    target: os.stat_result | None


@dataclass(frozen=True)
class _JournaledFileWrite:
    plan: PreparedFileWrite
    evidence: FileRecoveryEvidence
    original: _FolderAndFile


def _identity(info: os.stat_result) -> _Identity:
    if not info.st_ino:
        raise ValueError("文件系统未提供稳定的文件身份。")
    return info.st_dev, info.st_ino


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _path_parts(value: object) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise ValueError("目标路径缺失。")
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or path.as_posix() != value:
        raise ValueError("目标路径格式无效。")
    for part in path.parts:
        if (part == ".." or part.casefold() in {".git", ".ruocun"} or "\\" in part or ":" in part
                or "\0" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()):
            raise ValueError("目标路径无法安全核验。")
    return path.parts


def _root(path: Path) -> Path:
    if not path.is_absolute() or (os.name == "nt" and path.drive.startswith("\\\\")):
        raise ValueError("工作区无法安全核验。")
    if path.resolve(strict=True) != path:
        raise ValueError("工作区路径已改变。")
    return path


def _scan(root: Path, parts: tuple[str, ...]) -> _FolderAndFile:
    current = root
    directories: list[_Identity] = []
    for part in ("", *parts[:-1]):
        if part:
            current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if not directories:
                raise
            return _FolderAndFile(tuple(directories), None)
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("目录路径不是可核验的普通目录。")
        directories.append(_identity(info))
    try:
        target = (current / parts[-1]).lstat()
    except FileNotFoundError:
        return _FolderAndFile(tuple(directories), None)
    if _linked(target) or not stat.S_ISREG(target.st_mode) or target.st_nlink != 1:
        raise ValueError("目标不是可核验的普通文件。")
    return _FolderAndFile(tuple(directories), target)


def _version(info: os.stat_result | None) -> tuple[_Identity, int, int, int] | None:
    if info is None:
        return None
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _same_snapshot(first: _FolderAndFile, second: _FolderAndFile) -> bool:
    return first.directories == second.directories and _version(first.target) == _version(second.target)


@contextmanager
def _read_stable(root: Path, parts: tuple[str, ...], snapshot: _FolderAndFile) -> Iterator[BinaryIO]:
    version = _version(snapshot.target)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    fd = os.open(root.joinpath(*parts), flags)
    with os.fdopen(fd, "rb") as stream:
        if _version(os.fstat(fd)) != version:
            raise ValueError("打开目标时文件版本已改变。")
        yield stream
        if _version(os.fstat(fd)) != version:
            raise ValueError("读取期间文件版本已改变。")
    if not _same_snapshot(snapshot, _scan(root, parts)):
        raise ValueError("读取后目标路径已改变。")


def _sha256(root: Path, parts: tuple[str, ...], snapshot: _FolderAndFile) -> str | None:
    if snapshot.target is None:
        return None
    if snapshot.target.st_size > _MAX_VERIFY_BYTES:
        raise ValueError("目标超出自动核验大小限制。")
    with _read_stable(root, parts, snapshot) as stream:
        digest = hashlib.sha256()
        remaining = snapshot.target.st_size
        while remaining:
            chunk = stream.read(min(remaining, 65536))
            if not chunk:
                raise ValueError("读取期间文件变短。")
            digest.update(chunk)
            remaining -= len(chunk)
        if stream.read(1):
            raise ValueError("读取期间文件版本已改变。")
    return digest.hexdigest()


def readRecoveryText(relative_path: str, workspace_root: Path,
                     may_read: Callable[[str], bool], max_bytes: int) -> str:
    """只向恢复核验提供有界文本，读取前后核对路径及文件版本。"""
    root = _root(workspace_root)
    parts = _path_parts(relative_path)
    if classifyPath(str(root), relative_path).external:
        raise ToolRejected("目标无法在工作区内核验。")
    snapshot = _scan(root, parts)
    if snapshot.target is None:
        raise ToolRejected("目标不存在。")
    target = root.joinpath(*parts).resolve(strict=True)
    canonical = target.relative_to(root).as_posix()
    _path_parts(canonical)
    if credentialFile(target) or not all(may_read(path) for path in dict.fromkeys((relative_path, canonical))):
        raise ToolRejected("当前恢复权限不允许读取此文件。")
    with _read_stable(root, parts, snapshot) as stream:
        sample = stream.read(max_bytes + 1)
    truncated = len(sample) > max_bytes
    encoding = "utf-16" if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    prefix = codecs.getincrementaldecoder(encoding)().decode(sample[:max_bytes], final=not truncated)
    if "\0" in prefix:
        raise ToolRejected("恢复核验只允许读取文本。")
    return prefix + ("\n[文件较大，只显示开头]" if truncated else "") or "[文件为空]"


def _prepare(
    ctx: ToolContext, absolute: str, plan: PreparedFileWrite,
) -> _JournaledFileWrite | None:
    if credentialFile(absolute):
        return None
    try:
        root = _root(Path(ctx.workspaceRoot))
        relative = Path(absolute).relative_to(root).as_posix()
        parts = _path_parts(relative)
        original = _scan(root, parts)
    except (OSError, ValueError, RuntimeError):
        # 已授权的其它路径继续由正常工具处理，恢复时仍需独立证据。
        return None
    if plan.expect_missing and original.target is not None:
        raise ToolRejected("准备写入时目标文件已出现，请先读取。")
    after = plan.content.encode("utf-8")
    if len(after) > _MAX_VERIFY_BYTES or original.target is not None and original.target.st_size > _MAX_VERIFY_BYTES:
        return None
    try:
        before_sha256 = _sha256(root, parts, original)
    except (OSError, ValueError, RuntimeError) as error:
        raise ToolRejected("准备写入时无法核验原文件，请重新读取。") from error
    if original.target is not None:
        checkReadBaseline(absolute, relative, ctx)
    if plan.source_sha256 is not None and plan.source_sha256 != before_sha256:
        raise ToolRejected("准备写入时文件内容已改变，请重新读取。")
    return _JournaledFileWrite(plan, {
        "version": 1,
        "relative_path": relative,
        "workspace_identity": list(original.directories[0]),
        "parent_depth": len(original.directories) - 1,
        "parent_identity": list(original.directories[-1]),
        "before_identity": list(_identity(original.target)) if original.target is not None else None,
        "before_sha256": before_sha256,
        "after_sha256": hashlib.sha256(after).hexdigest(),
    }, original)


async def runRecoverableFileWrite(
    absolute: str, ctx: ToolContext, prepare: Callable[[], PreparedFileWrite], *, track_write: bool = False,
) -> str:
    persist = ctx.persistFileRecoveryEvidence

    def publish(plan: PreparedFileWrite) -> str:
        if ctx.signal.is_set():
            raise InterruptedError("工具调用已取消")
        atomicWrite(absolute, plan.content)
        refreshReadBaseline(absolute, ctx)
        if track_write:
            ctx.pendingUnverifiedWrites.add(absolute)
        return plan.result

    def prepare_or_publish() -> str | _JournaledFileWrite:
        with fileLock(absolute):
            if ctx.signal.is_set():
                raise InterruptedError("工具调用已取消")
            plan = prepare()
            pending = _prepare(ctx, absolute, plan) if persist is not None else None
            return publish(plan) if pending is None else pending

    result = await runFileIO(prepare_or_publish)
    if isinstance(result, str):
        return result
    assert persist is not None
    await persist(result.evidence)

    def publish_if_unchanged() -> str:
        with fileLock(absolute):
            try:
                root = _root(Path(ctx.workspaceRoot))
                parts = _path_parts(result.evidence["relative_path"])
                current = _scan(root, parts)
                same = (_same_snapshot(result.original, current)
                        and _sha256(root, parts, current) == result.evidence["before_sha256"])
            except (OSError, ValueError, RuntimeError) as error:
                raise ToolRejected("等待写入期间无法重新核验文件，请重新读取。") from error
            if not same:
                raise ToolRejected("等待写入期间目标已改变，请重新读取。")
            return publish(result.plan)

    return await runFileIO(publish_if_unchanged)


def _recorded_identity(value: object) -> _Identity:
    if (not isinstance(value, list) or len(value) != 2 or any(type(part) is not int for part in value)
            or value[0] < 0 or value[1] <= 0):
        raise ValueError("路径身份字段无效。")
    return value[0], value[1]


def _recorded_hash(value: object) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("内容摘要字段无效。")
    return value


def verifyFileRecoveryEvidence(evidence: FileRecoveryEvidence, workspace_root: Path) -> FileRecoveryObservation:
    """核对当前目标，保留执行历史中的不确定性。"""
    try:
        if type(evidence.get("version")) is not int or evidence["version"] != 1:
            raise ValueError("证据版本无效。")
        root = _root(workspace_root)
        parts = _path_parts(evidence.get("relative_path"))
        workspace_identity = _recorded_identity(evidence.get("workspace_identity"))
        parent_identity = _recorded_identity(evidence.get("parent_identity"))
        depth = evidence.get("parent_depth")
        if type(depth) is not int or not 0 <= depth < len(parts):
            raise ValueError("父目录字段无效。")
        before_sha256 = evidence["before_sha256"]
        before_identity = evidence["before_identity"]
        if before_sha256 is not None or before_identity is not None:
            before_sha256 = _recorded_hash(before_sha256)
            before_identity = _recorded_identity(before_identity)
            if depth != len(parts) - 1:
                raise ValueError("原文件的父目录记录不完整。")
        after_sha256 = _recorded_hash(evidence.get("after_sha256"))
        observed = _scan(root, parts)
        if (observed.directories[0] != workspace_identity or len(observed.directories) <= depth
                or observed.directories[depth] != parent_identity):
            return FileRecoveryObservation("conflict", "工作区或原有父目录身份已改变。")
        current_hash = _sha256(root, parts, observed)
        if current_hash == after_sha256:
            return FileRecoveryObservation("target_satisfied", "当前文件完整内容与预期写入结果一致。", current_hash)
        current_identity = _identity(observed.target) if observed.target is not None else None
        if (current_hash == before_sha256 and current_identity == before_identity
                and len(observed.directories) == depth + 1):
            return FileRecoveryObservation("precondition_matches", "当前目标符合写入前记录，原操作结果仍待确认。", current_hash)
        return FileRecoveryObservation("conflict", "当前路径或文件内容与原状态及预期结果均不一致。", current_hash)
    except (KeyError, OSError, ValueError, RuntimeError):
        return FileRecoveryObservation("unverifiable", "路径、文件或恢复证据无法核验。")
