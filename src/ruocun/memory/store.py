"""读取多个作用域的 Markdown 记忆并保留来源身份。写入只发往若存原生存储，兼容来源保持只读。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import stat
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path, PureWindowsPath
from threading import Event, Lock
from typing import Any, Literal
from uuid import uuid4

from ..config.compat import Compatibility, CompatibilitySource
from ..platform.file_contract import AtomicFileError
from ..platform.windows.durable_file import (
    AtomicPublishPreReplaceError,
    PrivateDirectory,
    atomic_publish,
    sync_directory,
)
from ..tools.types import ToolRejected
from .coordination import memoryLease
from .frontmatter import parseMemoryFile, serializeMemory
from .identity import agentDirectory, projectId, projectRoot
from .types import Memory, MemoryType, Scope
from .validate import Verdict, _validate

_SCOPE_ORDER: tuple[Scope, ...] = ("project", "user", "knowledge")
_COMMAND_ORDER: tuple[Scope, ...] = ("user", "knowledge", "project")
_MUTATION_LOCK = Lock()
_MAX_FILE_BYTES = 256 * 1024


@dataclass(frozen=True)
class MemoryEntry:
    memory: Memory
    scope: Scope
    path: Path
    source: CompatibilitySource | None
    contentDigest: str = ""


@dataclass(frozen=True)
class UpsertResult:
    action: Literal["added", "updated"]
    name: str


@dataclass(frozen=True)
class DeleteResult:
    removed: tuple[str, ...]
    readOnly: bool
    locked: bool
    foreign: bool = False


@dataclass(frozen=True)
class _Directory:
    path: Path
    source: CompatibilitySource | None = None


def routeScope(kind: MemoryType) -> Scope:
    if kind == "procedural":
        return "knowledge"
    # Preference type never silently grants cross-project scope.
    return "project"


def slug(text: str) -> str:
    chars = (char if unicodedata.category(char)[0] in "LN" else " "
             for char in unicodedata.normalize("NFC", text).lower())
    name = "-".join("".join(chars).split())
    encoded = name.encode("utf-16-le")
    if len(encoded) > 80:
        return encoded[:62].decode("utf-16-le", errors="ignore") + "-" + hashlib.sha256(name.encode()).hexdigest()[:8]
    return name or "mem"


def projectIdOf(workspaceRoot: Path) -> str:
    return projectId(workspaceRoot)


def keepKnowledgeForProject(memory: Memory, projectId: str) -> bool:
    return bool(memory.origin and memory.origin == projectId)


def dedupKey(memory: Memory) -> str:
    return slug(memory.title) if memory.title and memory.title.strip() else memory.name


def isMemoryName(name: str) -> bool:
    return bool(name and not name.endswith((" ", ".")) and not PureWindowsPath(name).is_reserved()
                and all(char not in '<>:"/\\|?*' and ord(char) >= 32 for char in name))


def _today() -> str:
    return datetime.now(UTC).date().isoformat()


def _regular(file: Path, *, mutable: bool = False) -> bool:
    info = file.lstat()
    return (stat.S_ISREG(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (not mutable or info.st_nlink == 1))


def _readSnapshot(file: Path, *, mutable: bool = False) -> tuple[Memory, bytes] | None:
    if not _regular(file, mutable=mutable):
        return None
    with file.open("rb") as stream:
        raw = stream.read(_MAX_FILE_BYTES + 1)
    if len(raw) > _MAX_FILE_BYTES:
        return None
    memory = parseMemoryFile(file.stem, raw.decode("utf-8"))
    if memory is None:
        return None
    return memory, raw


def _checkCancellation(signal: Event | None) -> None:
    if signal is not None and signal.is_set():
        raise ToolRejected("记忆操作已取消。")


class MemoryStore:
    def __init__(
        self, cwd: Path, userRoot: Path, compatibility: Compatibility, *,
        today: Callable[[], str] | None = None,
        agentName: str = "", agentScope: str = "",
        eventRetentionDays: int = 90,
    ) -> None:
        self.cwd = cwd
        self.projectRoot = projectRoot(cwd)
        self.projectId = projectId(cwd)
        self.userRoot = userRoot
        self.compatibility = compatibility
        self.agentName, self.agentScope = agentName, agentScope
        if type(eventRetentionDays) is not int or not 1 <= eventRetentionDays <= 3650:
            raise ValueError("Memory event retention must be 1..3650 days")
        self.eventRetentionDays = eventRetentionDays
        self.defaultScope: Scope | None = None
        self.today = today if today is not None else _today
        self._native: dict[Scope, Path] = {
            "project": self.projectRoot / ".ruocun" / "memory",
            "user": userRoot / "memory",
            "knowledge": userRoot / "knowledge",
        }
        self.allowedScopes: tuple[Scope, ...] = _SCOPE_ORDER
        if agentName:
            name = agentName.replace(":", "-")
            if not isMemoryName(name) or agentScope not in {"user", "project", "local"}:
                raise ValueError("Invalid agent memory identity")
            root = agentDirectory(cwd, userRoot, name, agentScope)
            self.defaultScope = "user" if agentScope == "user" else "project"
            self.allowedScopes = (self.defaultScope,)
            self._native[self.defaultScope] = root / "records"
        self._compatible: dict[Scope, list[_Directory]] = {scope: [] for scope in _SCOPE_ORDER}
        for source in compatibility.sources:
            if agentName:
                break
            if source.resource == "knowledge" and source.scope == "user":
                self._compatible["knowledge"].append(_Directory(Path(source.path), source))
            elif source.resource == "memory" and source.scope in ("project", "user"):
                self._compatible[source.scope].append(_Directory(Path(source.path), source))

    def forWorkspace(self, cwd: Path) -> MemoryStore:
        return self if cwd.resolve() == self.cwd.resolve() else MemoryStore(
            cwd, self.userRoot, self.compatibility, today=self.today,
            agentName=self.agentName, agentScope=self.agentScope, eventRetentionDays=self.eventRetentionDays)

    def _scan(self, directory: _Directory, scope: Scope, *, strictNative: bool) -> list[MemoryEntry]:
        try:
            root = directory.path.resolve(strict=True)
            if directory.source is None and root != directory.path.absolute():
                raise OSError("原生记忆目录包含重解析路径")
            files = list(root.iterdir())
        except FileNotFoundError:
            return []
        except (OSError, RuntimeError) as exc:
            if strictNative and directory.source is None:
                raise ToolRejected("原生记忆目录不可读，已保留现场。") from exc
            return []
        result: list[MemoryEntry] = []
        for file in files:
            if file.suffix != ".md":
                continue
            try:
                snapshot = _readSnapshot(file)
            except (OSError, UnicodeError):
                continue
            if snapshot is not None:
                memory, raw = snapshot
                result.append(MemoryEntry(memory, scope, file, directory.source, hashlib.sha256(raw).hexdigest()))
        return result

    def _load(
        self, scopes: Sequence[Scope], includeSuperseded: bool, *, strictNative: bool = False,
        includeForgotten: bool = False,
    ) -> list[MemoryEntry]:
        result: list[MemoryEntry] = []
        for scope in scopes:
            if scope not in self.allowedScopes:
                continue
            for directory in (_Directory(self._native[scope]), *self._compatible[scope]):
                result.extend(entry for entry in self._scan(directory, scope, strictNative=strictNative)
                              if includeForgotten or not self._isForgotten(entry.scope, entry.memory))
        return result if includeSuperseded else [entry for entry in result if entry.memory.status == "active"]

    async def load(
        self, scopes: Sequence[Scope] = _SCOPE_ORDER, *, includeSuperseded: bool = False,
    ) -> list[MemoryEntry]:
        return await asyncio.to_thread(self._load, tuple(scopes), includeSuperseded)

    def projectionStates(self, versions: set[tuple[str, str]]) -> dict[tuple[str, str], Verdict]:
        """核对本次将发送的 Markdown 版本，只为可见的引用读取文件来源。"""
        if not versions:
            return {}
        project = projectIdOf(self.cwd)
        today = self.today()
        result: dict[tuple[str, str], Verdict] = {}
        seen: set[str] = set()
        for entry in self._load(_SCOPE_ORDER, False):
            memory = entry.memory
            if entry.scope == "knowledge" and not keepKnowledgeForProject(memory, project):
                continue
            identity = f"{entry.scope}/{memory.name}"
            if identity in seen:
                continue
            seen.add(identity)
            key = identity, entry.contentDigest
            if key not in versions:
                continue
            if (entry.scope == "user" and memory.type in {"user", "feedback"}
                    and memory.trust != "explicit" and memory.origin != self.projectId):
                continue
            from .engineering_provenance import eligible
            if not eligible(self, memory):
                continue
            from .learning import learningState
            events = [json.loads(file.read_text(encoding="utf-8"))
                      for file in self._eventDirectory(entry).glob("*.json")]
            if learningState(memory, events, entry.contentDigest) == "quarantined":
                continue
            if entry.scope == "project" or (entry.scope == "knowledge" and memory.origin == project):
                result[key] = _validate(memory, self.cwd, today)
            else:
                result[key] = "stale" if memory.validUntil and memory.validUntil < today else "ok"
        return result

    def _loadNative(self, scope: Scope, includeSuperseded: bool) -> list[MemoryEntry]:
        if scope not in self.allowedScopes:
            return []
        entries = [entry for entry in self._scan(_Directory(self._native[scope]), scope, strictNative=True)
                   if not self._isForgotten(entry.scope, entry.memory)]
        return entries if includeSuperseded else [entry for entry in entries if entry.memory.status == "active"]

    async def loadNative(self, scope: Scope, *, includeSuperseded: bool = False) -> list[MemoryEntry]:
        return await asyncio.to_thread(self._loadNative, scope, includeSuperseded)

    def _writable(self, scope: Scope) -> Path:
        if scope not in self.allowedScopes:
            raise ToolRejected("该代理的记忆范围不允许此项写入。")
        directory = self._native[scope].absolute()
        try:
            if directory.resolve() != directory:
                raise ToolRejected("原生记忆目录包含重解析路径，未修改。")
            for compatible in self._compatible.values():
                for entry in compatible:
                    root = entry.path.resolve()
                    if directory.is_relative_to(root) or root.is_relative_to(directory):
                        raise ToolRejected("原生记忆目录与只读兼容来源重叠，未修改。")
        except (OSError, RuntimeError) as exc:
            raise ToolRejected("无法核对原生记忆目录，未修改。") from exc
        return directory

    def _persistIdentity(self) -> None:
        target = self.projectRoot / ".ruocun" / "project-id"
        if not target.exists():
            self._publishBytes(target, self.projectId.encode("ascii"))

    @staticmethod
    def _forgetKeys(memory: Memory) -> set[str]:
        # No deleted text is retained. Names, aliases and body fingerprints prevent
        # stale extraction/consolidation from recreating forgotten facts.
        return {memory.name, dedupKey(memory), *memory.parents,
                "body-" + hashlib.sha256(memory.text.encode()).hexdigest(),
                *("evidence-" + hashlib.sha256((item.session + "\0" + item.message + "\0" + item.toolCallId).encode()).hexdigest()
                  for item in memory.evidence)}

    def _forgottenPath(self, scope: Scope, memory: Memory, key: str) -> Path:
        owner = (memory.origin or self.projectId) if scope == "knowledge" else ""
        digest = hashlib.sha256((owner + "\0" + key).encode()).hexdigest()
        return self._native[scope] / ".forgotten" / f"{digest}.json"

    def _isForgotten(self, scope: Scope, memory: Memory) -> bool:
        if memory.locked:
            return False
        return any(self._forgottenPath(scope, memory, key).exists() for key in self._forgetKeys(memory))

    def _checkRemembered(self, scope: Scope, memory: Memory) -> None:
        if self._isForgotten(scope, memory):
            raise ToolRejected("该记忆已被明确忘记；旧会话不能重新写入。用户明确重新要求后可用 remember_again。")

    async def recordEvent(self, entry: MemoryEntry, event: str, *, session: str, reference: str,
                          evidence: dict[str, Any] | None = None) -> None:
        if event not in {"recalled", "adopted", "passed", "failed", "unverified", "not_applicable"}:
            raise ValueError("Unknown memory event")
        await asyncio.to_thread(self._recordEvent, entry, event, session, reference, evidence)

    def _recordEvent(self, entry: MemoryEntry, event: str, session: str, reference: str,
                     evidence: dict[str, Any] | None) -> None:
        if entry.source is not None or self._isForgotten(entry.scope, entry.memory):
            return
        record: dict[str, Any] = {"scope": entry.scope, "project": self.projectId, "name": entry.memory.name,
                  "revision": entry.memory.revision, "event": event, "date": self.today(),
                  "contentDigest": entry.contentDigest,
                  "session": session, "reference": reference, "evidence": evidence or {}}
        key = {field: record[field] for field in ("scope", "project", "name", "revision", "contentDigest", "event", "session", "reference")}
        identity = hashlib.sha256(json.dumps(key, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        directory = self._writable(entry.scope)
        with _MUTATION_LOCK, memoryLease(directory):
            current = self._occupantSnapshot(entry.path)
            if current is None or not self._matchesSnapshot(entry, current):
                raise ToolRejected("记忆版本已变，未记录旧版本反馈。")
            if record["evidence"].get("learning_support") or record["evidence"].get("counterexample"):
                from .engineering_provenance import eligible
                from .validate import _validate
                if _validate(entry.memory, self.cwd, self.today()) != "ok" or not eligible(self, entry.memory):
                    record["evidence"]["learning_support"] = False
                    record["evidence"]["counterexample"] = False
            if record["evidence"].get("learning_support"):
                previous = [json.loads(file.read_text(encoding="utf-8"))
                            for file in self._eventDirectory(entry).glob("*.json")]
                task = record["evidence"].get("task")
                adopted = any(item.get("event") == "adopted" and item.get("session") == session
                              and item.get("contentDigest") == entry.contentDigest
                              and item.get("evidence", {}).get("task") == task for item in previous)
                from .learning import learningState
                record["evidence"]["learning_support"] = adopted and learningState(
                    entry.memory, previous, entry.contentDigest) == "pending"
            target = self._eventDirectory(entry) / f"{identity}.json"
            if not target.exists():
                self._publishBytes(target, json.dumps(record, ensure_ascii=False).encode())

    async def statistics(self, entry: MemoryEntry) -> dict[str, int]:
        if entry.source is not None:
            return {}
        def read() -> dict[str, int]:
            counts: dict[str, int] = {}
            for file in self._eventDirectory(entry).glob("*.json"):
                event = json.loads(file.read_text(encoding="utf-8"))
                if (event.get("name") == entry.memory.name and event.get("revision") == entry.memory.revision
                        and event.get("date", "") >= self._eventCutoff()):
                    kind = event["event"]
                    counts[kind] = counts.get(kind, 0) + 1
            return counts
        return await asyncio.to_thread(read)

    async def learningState(self, entry: MemoryEntry) -> str:
        from .learning import learningState
        def read() -> str:
            events = [json.loads(file.read_text(encoding="utf-8"))
                      for file in self._eventDirectory(entry).glob("*.json")]
            return learningState(entry.memory, events, entry.contentDigest)
        return await asyncio.to_thread(read)

    def _eventDirectory(self, entry: MemoryEntry) -> Path:
        return self._native[entry.scope] / ".events" / hashlib.sha256(entry.memory.name.encode()).hexdigest()[:24]

    def _eventCutoff(self) -> str:
        return (date.fromisoformat(self.today()) - timedelta(days=self.eventRetentionDays)).isoformat()

    async def pruneEvents(self, scope: Scope) -> None:
        def prune() -> None:
            root = self._native[scope] / ".events"
            if not root.exists():
                return
            with _MUTATION_LOCK, memoryLease(self._writable(scope)):
                revisions = {entry.memory.name: (entry.memory.revision, entry.contentDigest)
                             for entry in self._loadNative(scope, True)}
                records = [json.loads(file.read_text(encoding="utf-8")) for file in root.glob("*/*.json")]
                retained_tasks = {(item.get("name"), item.get("revision"), item.get("contentDigest"), item.get("session"),
                                   item.get("evidence", {}).get("task")) for item in records
                                  if item.get("evidence", {}).get("learning_support")}
                for file in root.glob("*/*.json"):
                    if not _regular(file, mutable=True):
                        continue
                    event = json.loads(file.read_text(encoding="utf-8"))
                    proof = event.get("evidence", {})
                    if ((event.get("revision"), event.get("contentDigest")) == revisions.get(event.get("name"))
                            and (proof.get("learning_support") or proof.get("counterexample")
                                 or event.get("event") == "adopted" and
                                 (event.get("name"), event.get("revision"), event.get("contentDigest"), event.get("session"),
                                  proof.get("task")) in retained_tasks)):
                        continue  # Current-revision lifecycle proofs outlive ordinary usage metrics.
                    if event.get("date", "") < self._eventCutoff():
                        file.unlink()
        await asyncio.to_thread(prune)

    async def retentionRecord(self, entry: MemoryEntry) -> Memory:
        if entry.source is not None:
            return replace(entry.memory, uses=0)
        def read() -> Memory:
            events = [json.loads(file.read_text(encoding="utf-8"))
                      for file in self._eventDirectory(entry).glob("*.json")]
            current = [event for event in events if event.get("revision") == entry.memory.revision
                       and event.get("event") in {"adopted", "passed"}
                       and event.get("date", "") >= self._eventCutoff()]
            last = max([entry.memory.lastUsed, *(event["date"] for event in current)])
            return replace(entry.memory, lastUsed=last, uses=sum(event["event"] == "passed" for event in current))
        return await asyncio.to_thread(read)

    @staticmethod
    def _occupantSnapshot(target: Path) -> tuple[Memory, bytes] | None:
        try:
            snapshot = _readSnapshot(target, mutable=True)
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as exc:
            raise ToolRejected("目标记忆不可读，保留原文件。") from exc
        if (snapshot is None or snapshot[0].status not in ("active", "superseded")
                or snapshot[0].type not in ("user", "feedback", "semantic", "procedural", "episodic")):
            raise ToolRejected("目标记忆格式无效，保留原文件。")
        return snapshot

    @staticmethod
    def _occupant(target: Path) -> Memory | None:
        snapshot = MemoryStore._occupantSnapshot(target)
        return snapshot[0] if snapshot is not None else None

    @staticmethod
    def _serialize(memory: Memory) -> bytes:
        if memory.constraints:
            from .constraints import renderConstraints
            if renderConstraints(memory.constraints) not in memory.text:
                raise ToolRejected("结构化约束正文必须保留程序生成的完整原句，未写入。")
        metadata = (memory.name, memory.title, memory.type, memory.created, memory.lastUsed,
                    memory.source, memory.sourceHash, memory.status, memory.supersededBy,
                    memory.validUntil, memory.origin)
        if any(value is not None and ("\r" in value or "\n" in value) for value in metadata):
            raise ToolRejected("记忆元数据须为单行，保留原文件。")
        serialized = serializeMemory(memory)
        expected = replace(memory, text=memory.text.replace("\r\n", "\n").strip())
        if parseMemoryFile(memory.name, serialized) != expected:
            raise ToolRejected("记忆元数据无法完整保存，保留原文件。")
        try:
            data = serialized.encode("utf-8")
            if len(data) > _MAX_FILE_BYTES:
                raise ToolRejected("记忆超过文件大小预算，请拆分后保存。")
            return data
        except UnicodeError as exc:
            raise ToolRejected("记忆写入前检查失败，保留原文件。") from exc

    @staticmethod
    def _publish(target: Path, memory: Memory) -> None:
        MemoryStore._publishBytes(target, MemoryStore._serialize(memory))

    @staticmethod
    def _publishBytes(target: Path, data: bytes) -> None:
        try:
            target.parent.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ToolRejected("记忆写入前检查失败，保留原文件。") from exc
        try:
            atomic_publish(target, data)
        except AtomicPublishPreReplaceError as exc:
            if exc.replacement_uncertain:
                raise
            raise ToolRejected("记忆发布未发生，保留原文件。") from exc

    @staticmethod
    def _ownsEntry(directory: Path, entry: MemoryEntry) -> bool:
        return (entry.source is None and not entry.memory.locked and bool(entry.contentDigest)
                and entry.path.parent == directory and entry.path.suffix == ".md"
                and isMemoryName(entry.path.stem))

    @staticmethod
    def _matchesSnapshot(entry: MemoryEntry, current: tuple[Memory, bytes]) -> bool:
        return current[0] == entry.memory and hashlib.sha256(current[1]).hexdigest() == entry.contentDigest

    def _unlink(self, entry: MemoryEntry, *, strict: bool = True, signal: Event | None = None) -> bool:
        directory = self._writable(entry.scope)
        if not self._ownsEntry(directory, entry):
            if strict:
                raise ToolRejected("记忆目标已变化，未删除。")
            return False
        if not directory.exists():
            return False
        with PrivateDirectory(directory):
            try:
                current = self._occupantSnapshot(entry.path)
            except ToolRejected:
                if strict:
                    raise
                return False
            if current is None:
                return False
            if not self._matchesSnapshot(entry, current):
                if strict:
                    raise ToolRejected("记忆已变化或锁定，保留原文件。")
                return False
            _checkCancellation(signal)
            try:
                entry.path.unlink()
            except FileNotFoundError:
                return False
            sync_directory(directory)
        return True

    def _publishPreserving(
        self, target: Path, data: bytes, original: tuple[Memory, bytes], signal: Event | None,
    ) -> bool:
        while True:
            # 保留能识别正式文件名的前缀，并给发布器追加的临时后缀
            # 预留足够的 Windows 路径长度。
            backup = target.with_name(f".{target.stem}.{uuid4().hex[:12]}.bak")
            try:
                backup.lstat()
            except FileNotFoundError:
                break
        _checkCancellation(signal)
        self._publishBytes(backup, original[1])
        if not _regular(backup, mutable=True) or backup.read_bytes() != original[1]:
            raise RuntimeError("记忆恢复副本未确认，已停止替换。")
        try:
            current = self._occupantSnapshot(target)
        except ToolRejected:
            return False
        if current != original:
            return False
        _checkCancellation(signal)
        self._publishBytes(target, data)
        # 正式替换已经确认，恢复材料只作为可选辅助。
        try:
            with PrivateDirectory(target.parent):
                if _regular(backup, mutable=True) and backup.read_bytes() == original[1]:
                    backup.unlink()
                    sync_directory(target.parent)
        except (OSError, AtomicFileError):
            pass
        return True

    def _publishExpected(
        self, scope: Scope, memory: Memory, expected: MemoryEntry | None,
        preserveOriginal: bool, signal: Event | None,
        analysisBaseline: list[dict[str, Any]] | None = None,
    ) -> bool:
        with _MUTATION_LOCK, memoryLease(self._writable(scope)):
            _checkCancellation(signal)
            directory = self._writable(scope)
            self._persistIdentity()
            self._checkRemembered(scope, memory)
            if analysisBaseline is not None:
                from .analysis import freezeCatalog, targetCatalog
                key = dedupKey(memory)
                current_catalog = freezeCatalog(self._loadNative(scope, True))
                if targetCatalog(current_catalog, memory.name, key) != targetCatalog(analysisBaseline, memory.name, key):
                    return False
                if memory.fingerprints or memory.source not in {None, "inferred", "user_stated"}:
                    from .validate import _validate
                    if _validate(memory, self.cwd, self.today()) != "ok":
                        return False
            if expected is None:
                if not isMemoryName(memory.name):
                    raise ToolRejected("记忆名不能用作安全文件名，未写入。")
                target = directory / f"{memory.name}.md"
                try:
                    target.lstat()
                except FileNotFoundError:
                    pass
                else:
                    return False
            else:
                if (expected.scope != scope or memory.name != expected.memory.name
                        or not self._ownsEntry(directory, expected)):
                    return False
                target = expected.path
                try:
                    current = self._occupantSnapshot(target)
                except ToolRejected:
                    return False
                if current is None or not self._matchesSnapshot(expected, current):
                    return False
                if expected.memory.constraints and (not memory.constraints or memory.text != expected.memory.text
                        and memory.constraints == expected.memory.constraints):
                    raise ToolRejected("结构化约束不接受自由文本自动改写，须重新核对用户完整原句。")
                if preserveOriginal:
                    return self._publishPreserving(target, self._serialize(memory), current, signal)
            _checkCancellation(signal)
            self._checkRemembered(scope, memory)
            self._publish(target, memory)
            return True

    async def publishExpected(
        self, scope: Scope, memory: Memory, expected: MemoryEntry | None, *,
        preserveOriginal: bool = False, signal: Event | None = None,
        analysisBaseline: list[dict[str, Any]] | None = None,
    ) -> bool:
        return await asyncio.to_thread(self._publishExpected, scope, memory, expected, preserveOriginal, signal, analysisBaseline)

    def _touchConfirmed(self, entry: MemoryEntry, today: str, signal: Event | None) -> bool:
        with _MUTATION_LOCK, memoryLease(self._writable(entry.scope)):
            _checkCancellation(signal)
            directory = self._writable(entry.scope)
            # 已确认的锁定事实只允许刷新日期，正文和其他元数据须保留。
            # 兼容来源只读，不能刷新日期。
            unlocked = replace(entry, memory=replace(entry.memory, locked=False))
            if not self._ownsEntry(directory, unlocked):
                return False
            try:
                current = self._occupantSnapshot(entry.path)
            except ToolRejected:
                return False
            if current is None or not self._matchesSnapshot(entry, current):
                return False
            memory = replace(entry.memory, lastUsed=today)
            return self._publishPreserving(entry.path, self._serialize(memory), current, signal)

    async def touchConfirmed(self, entry: MemoryEntry, today: str, *, signal: Event | None = None) -> bool:
        return await asyncio.to_thread(self._touchConfirmed, entry, today, signal)

    def _deleteExpected(self, entry: MemoryEntry, signal: Event | None) -> bool:
        with _MUTATION_LOCK, memoryLease(self._writable(entry.scope)):
            _checkCancellation(signal)
            if entry.source is not None or entry.memory.locked:
                return False
            return self._unlink(entry, strict=False, signal=signal)

    async def deleteExpected(self, entry: MemoryEntry, *, signal: Event | None = None) -> bool:
        return await asyncio.to_thread(self._deleteExpected, entry, signal)

    @staticmethod
    def _readMarker(target: Path) -> int:
        try:
            if not _regular(target, mutable=True):
                raise ToolRejected("整理标记不是可安全使用的原生文件，保留原件。")
            text = target.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            return 0
        except (OSError, UnicodeError) as exc:
            raise ToolRejected("整理标记无法读取，保留原件。") from exc
        if not re.fullmatch(r"-?[0-9]+", text):
            raise ToolRejected("整理标记格式无效，保留原件。")
        try:
            return int(text)
        except ValueError as exc:
            raise ToolRejected("整理标记格式无效，保留原件。") from exc

    def _readConsolidationMarker(self, scope: Scope) -> int:
        return self._readMarker(self._writable(scope) / ".last-consolidation")

    async def readConsolidationMarker(self, scope: Scope) -> int:
        return await asyncio.to_thread(self._readConsolidationMarker, scope)

    def _writeConsolidationMarker(self, scope: Scope, now: int, signal: Event | None) -> None:
        with _MUTATION_LOCK:
            _checkCancellation(signal)
            target = self._writable(scope) / ".last-consolidation"
            self._readMarker(target)
            _checkCancellation(signal)
            self._publishBytes(target, str(now).encode("ascii"))

    async def writeConsolidationMarker(self, scope: Scope, now: int, *, signal: Event | None = None) -> None:
        await asyncio.to_thread(self._writeConsolidationMarker, scope, now, signal)

    def _upsert(self, scope: Scope, candidate: Memory, signal: Event | None, rememberAgain: bool = False) -> UpsertResult:
        with _MUTATION_LOCK, memoryLease(self._writable(scope)):
            _checkCancellation(signal)
            directory = self._writable(scope)
            self._persistIdentity()
            if scope in {"project", "knowledge"}:
                candidate = replace(candidate, origin=self.projectId)
            if rememberAgain:
                for key in self._forgetKeys(candidate):
                    self._forgottenPath(scope, candidate, key).unlink(missing_ok=True)
                forgotten = directory / ".forgotten"
                if forgotten.exists():
                    sync_directory(forgotten)
            self._checkRemembered(scope, candidate)
            entries = self._load((scope,), True, strictNative=True)
            key = dedupKey(candidate)
            match = next((entry for entry in entries if entry.memory.status == "active"
                          and (scope != "knowledge" or entry.memory.origin == candidate.origin)
                          and not entry.memory.locked and (entry.memory.name in (candidate.name, candidate.name + "-" + self.projectId[-8:])
                                                           or dedupKey(entry.memory) == key)), None)
            if match is not None and match.source is not None:
                raise ToolRejected("匹配记忆来自只读兼容来源，请明确导入原生数据后再修改。")
            if match is not None and match.memory.constraints and (not candidate.constraints
                    or candidate.text != match.memory.text and candidate.constraints == match.memory.constraints):
                raise ToolRejected("旧约束不能降级为自由摘要，须通过结构化入口核对新原句。")
            memory = candidate if match is None else replace(candidate,
                name=match.memory.name, title=candidate.title or match.memory.title,
                created=match.memory.created, uses=match.memory.uses,
                revision=match.memory.revision + 1,
                importance=max(match.memory.importance, candidate.importance))
            if not isMemoryName(memory.name):
                raise ToolRejected("记忆名不能用作安全文件名，未写入。")
            target = directory / f"{memory.name}.md"
            occupant = self._occupant(target)
            if occupant is not None and occupant.locked:
                index = 2
                while occupant is not None:
                    target = directory / f"{memory.name}-{index}.md"
                    index += 1
                    occupant = self._occupant(target)
                memory = replace(memory, name=target.stem)
            elif (occupant is not None and scope == "knowledge" and occupant.origin != candidate.origin):
                memory = replace(memory, name=memory.name + "-" + self.projectId[-8:])
                target = directory / f"{memory.name}.md"
                if target.exists():
                    raise ToolRejected("知识记忆目标冲突，保留原件。")
            elif occupant is not None and (match is None or occupant != match.memory):
                raise ToolRejected("写入目标已有另一条记忆，保留原文件。")
            _checkCancellation(signal)
            self._checkRemembered(scope, memory)
            self._publish(target, memory)
            if match is not None:
                for entry in entries:
                    if (entry.source is None and entry.path.parent == directory and entry.path != target
                            and (scope != "knowledge" or entry.memory.origin == memory.origin)
                            and not entry.memory.locked and dedupKey(entry.memory) == dedupKey(memory)):
                        try:
                            self._unlink(entry)
                        except ToolRejected as exc:
                            # 新数据已经对外发布，不能返回普通的未执行结果。
                            raise RuntimeError("已写入记忆，重复项清理未确认。") from exc
            return UpsertResult("added" if match is None else "updated", memory.name)

    async def upsert(self, scope: Scope, candidate: Memory, *, signal: Event | None = None,
                     rememberAgain: bool = False) -> UpsertResult:
        return await asyncio.to_thread(self._upsert, scope, candidate, signal, rememberAgain)

    def _delete(self, key: str, exactName: bool, signal: Event | None) -> DeleteResult:
        with _MUTATION_LOCK:
            _checkCancellation(signal)
            prefix, slash, rest = key.partition("/")
            explicit_scope = prefix if slash and prefix in _SCOPE_ORDER else None
            if explicit_scope:
                key = rest
            if not key.strip() or slash and explicit_scope is None:
                raise ToolRejected("请用明确的记忆名称或 scope/name。")
            scopes = (explicit_scope,) if explicit_scope else (_COMMAND_ORDER if exactName else _SCOPE_ORDER)
            entries = self._load(scopes, True, strictNative=True, includeForgotten=True)
            normalized = slug(key)
            matches = [entry for entry in entries if
                       (entry.path.stem == key if exactName else
                        entry.path.stem in (key, normalized) or bool(entry.memory.title
                                                                     and slug(entry.memory.title) == normalized))]
            if len({entry.scope for entry in matches}) > 1 and explicit_scope is None:
                raise ToolRejected("同名记忆存在于多个范围，请用 scope/name 明确要忘记的条目。")
            # Derived summaries retain parent identities and are forgotten too.
            matched_names = {(entry.scope, entry.memory.name) for entry in matches}
            while True:
                derived = [entry for entry in entries if entry not in matches
                           and any((entry.scope, parent) in matched_names for parent in entry.memory.parents)]
                if not derived:
                    break
                matches.extend(derived)
                matched_names.update((entry.scope, entry.memory.name) for entry in derived)
            writable = [entry for entry in matches if entry.source is None and not entry.memory.locked
                        and (entry.scope != "knowledge" or entry.memory.origin == self.projectId)]
            removed: list[str] = []
            _checkCancellation(signal)
            for entry in writable:
                try:
                    with memoryLease(self._writable(entry.scope)):
                        current = self._occupantSnapshot(entry.path)
                        if current is None or not self._matchesSnapshot(entry, current):
                            raise ToolRejected("记忆已更新，未忘记旧版本，请重读。")
                        # Publish the tombstone first: a crash cannot revive it.
                        for key in self._forgetKeys(entry.memory):
                            self._publishBytes(self._forgottenPath(entry.scope, entry.memory, key), b"{}")
                        deleted = self._unlink(entry)
                        for event_file in self._eventDirectory(entry).glob("*.json"):
                            event = json.loads(event_file.read_text(encoding="utf-8"))
                            if event.get("name") == entry.memory.name:
                                event_file.unlink()
                        if self._eventDirectory(entry).exists():
                            sync_directory(self._eventDirectory(entry))
                        for backup in self._native[entry.scope].glob(".*.bak"):
                            snapshot = _readSnapshot(backup, mutable=True)
                            if snapshot and self._forgetKeys(snapshot[0]) & self._forgetKeys(entry.memory):
                                backup.unlink()
                        sync_directory(self._native[entry.scope])
                except ToolRejected as exc:
                    if not removed:
                        raise
                    raise RuntimeError("部分记忆已删除，后续删除未确认。") from exc
                if deleted:
                    removed.append(entry.path.stem)
            return DeleteResult(tuple(removed), any(entry.source is not None for entry in matches),
                                any(entry.memory.locked for entry in matches),
                                any(entry.scope == "knowledge" and entry.memory.origin != self.projectId for entry in matches))

    async def delete(self, key: str, *, exactName: bool = False, signal: Event | None = None) -> DeleteResult:
        return await asyncio.to_thread(self._delete, key, exactName, signal)
