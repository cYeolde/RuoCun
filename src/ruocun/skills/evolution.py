"""Project-scoped experience -> candidate -> external receipt -> release/rollback.

Candidates are untrusted data. Only the operator's evaluator issues acceptance
receipts. The authority ledger lives outside the task workspace; host-level
isolation still depends on the configured execution sandbox and OS permissions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from ..memory.coordination import memoryLease
from ..memory.policy import memoryViews
from ..memory.secrets import findSecrets
from ..memory.store import MemoryEntry, MemoryStore
from ..tools.types import ToolRejected
from .package import (
    MAX_BUNDLE_BYTES,
    MAX_FILE_BYTES,
    MAX_FILES,
    bundleSnapshot,
    digest,
    safeResource,
)
from .skills import loadSkills
from .types import Skill

_ID = re.compile(r"[a-f0-9]{64}\Z")
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\Z")


class EvolutionStore:
    def __init__(self, memory: MemoryStore, *, allowSynthetic: bool = False) -> None:
        self.memory = memory
        self.root = memory.userRoot / "skill-evolution" / memory.projectId
        self.packages = memory.userRoot / "skills" / ".versions" / memory.projectId
        self.allowSynthetic = allowSynthetic

    @contextmanager
    def database(self) -> Iterator[sqlite3.Connection]:
        with memoryLease(self.root):
            db = sqlite3.connect(self.root / "authority.sqlite3", timeout=5)
            try:
                db.execute("CREATE TABLE IF NOT EXISTS records(kind TEXT,id TEXT,payload TEXT,mac TEXT,PRIMARY KEY(kind,id))")
                db.execute("CREATE TABLE IF NOT EXISTS secret(value BLOB)")
                db.execute("CREATE TABLE IF NOT EXISTS active(name TEXT PRIMARY KEY,payload TEXT)")
                if db.execute("SELECT value FROM secret").fetchone() is None:
                    db.execute("INSERT INTO secret VALUES(?)", (secrets.token_bytes(32),))
                with db:
                    yield db
            finally:
                db.close()

    @staticmethod
    def _put(db: sqlite3.Connection, kind: str, value: dict[str, Any]) -> str:
        identity = digest(value)
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True)
        key = db.execute("SELECT value FROM secret").fetchone()[0]
        mac = hmac.new(key, (kind + raw).encode(), hashlib.sha256).hexdigest()
        db.execute("INSERT OR IGNORE INTO records VALUES(?,?,?,?)", (kind, identity, raw, mac))
        return identity

    @staticmethod
    def _get(db: sqlite3.Connection, kind: str, identity: str) -> dict[str, Any]:
        if not _ID.fullmatch(identity):
            raise ToolRejected("无效的技能记录 ID。")
        row = db.execute("SELECT payload,mac FROM records WHERE kind=? AND id=?", (kind, identity)).fetchone()
        if row is None:
            raise ToolRejected("未找到可信技能记录。")
        key = db.execute("SELECT value FROM secret").fetchone()[0]
        expected = hmac.new(key, (kind + row[0]).encode(), hashlib.sha256).hexdigest()
        value: dict[str, Any] = json.loads(row[0])
        if not hmac.compare_digest(expected, row[1]) or digest(value) != identity:
            raise ToolRejected("技能记录完整性核对失败。")
        return value

    def get(self, kind: str, identity: str) -> dict[str, Any]:
        with self.database() as db:
            return self._get(db, kind, identity)

    @staticmethod
    def _state(db: sqlite3.Connection, name: str) -> dict[str, Any]:
        row = db.execute("SELECT payload FROM active WHERE name=?", (name,)).fetchone()
        if row is None:
            return {"name": name, "version": None, "generation": 0}
        value: dict[str, Any] = json.loads(row[0])
        proof = EvolutionStore._get(db, "activation", value.get("activation", ""))
        if proof != {key: item for key, item in value.items() if key != "activation"}:
            raise ToolRejected("技能激活指针完整性核对失败。")
        return value

    def state(self, name: str) -> dict[str, Any]:
        with self.database() as db:
            return self._state(db, name)

    def records(self, kind: str) -> list[dict[str, Any]]:
        with self.database() as db:
            return [{"id": identity, **self._get(db, kind, identity)}
                    for identity, in db.execute("SELECT id FROM records WHERE kind=? ORDER BY rowid", (kind,)).fetchall()]

    @staticmethod
    def source(entry: MemoryEntry) -> dict[str, Any]:
        return {"scope": entry.scope, "name": entry.memory.name, "revision": entry.memory.revision,
                "digest": entry.contentDigest}

    async def sourceValid(self, source: dict[str, Any]) -> bool:
        for view in await memoryViews(self.memory):
            if (self.source(view.entry) == source and view.entry.scope == "project"
                    and view.entry.memory.type in {"semantic", "procedural"}
                    and view.entry.memory.trust == "evidenced" and view.stage == "validated"
                    and view.verdict == "ok"):
                return True
        return False

    def packageFiles(self, version: str) -> dict[str, str]:
        record = self.get("package", version)
        directory = self.packages / version
        if directory.resolve(strict=True) != directory.absolute():
            raise ToolRejected("技能包路径被重定向，未加载。")
        hashes = bundleSnapshot(directory / "SKILL.md")
        if hashes != record["hashes"]:
            raise ToolRejected("技能版本文件已变化，拒绝读取或发布。")
        return {name: (directory / name).read_text(encoding="utf-8") for name in hashes}

    async def propose(self, entry: MemoryEntry, *, name: str | None = None, body: str | None = None,
                      description: str | None = None, resources: dict[str, str] | None = None,
                      requiredTools: list[str] | None = None, paths: list[str] | None = None,
                      expectedBase: str | None = None, expectedGeneration: int | None = None) -> str:
        if not await self.sourceValid(self.source(entry)):
            raise ToolRejected("技能草稿需要当前项目已复验、源码指纹匹配的技术经验。")
        name = name or "learned-" + hashlib.sha256(entry.memory.name.encode()).hexdigest()[:16]
        if not _NAME.fullmatch(name):
            raise ToolRejected("技能名须为小写英文、数字和连字符，最多 63 字符。")
        before = self.state(name)
        if expectedGeneration is not None and (before["generation"] != expectedGeneration or before["version"] != expectedBase):
            raise ToolRejected("技能基线已变，请读取当前版本后重新提出候选。")
        required = requiredTools or ["Read"]
        if not all(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,127}", tool) for tool in required):
            raise ToolRejected("无效的工具依赖。")
        condition = entry.memory.applicability or "使用前核对当前代码入口及来源版本。"
        detail = description or (entry.memory.title or entry.memory.name)[:140]
        router = body or (f"处理与“{detail}”相关、且满足来源经验适用条件的任务时使用。\n"
                          "先按需读取 references/experience.md，核对适用条件与当前代码。\n"
                          "执行其中适用的检查，以真实工具结果交付；不把历史通过当作本次完成。")
        if not router.strip() or len(router) > 4000 or not detail.strip() or len(detail) > 240:
            raise ToolRejected("技能入口或简介超过预算。")
        files = dict(resources or {})
        if any(not safeResource(path) for path in files) or "references/experience.md" in files:
            raise ToolRejected("资源路径无效或试图覆盖固定的经验证据。")
        files["references/experience.md"] = (f"# 经验来源\n适用条件：{condition}\n\n{entry.memory.text}\n\n"
            f"来源记录：project/{entry.memory.name} · rev={entry.memory.revision} · digest={entry.contentDigest}\n"
            "约定检查：\n" + "\n".join(entry.memory.verification))
        # Constraints are copied literally. A candidate cannot silently drop them.
        from ..memory.constraints import renderConstraints
        constraints = renderConstraints(entry.memory.constraints)
        if constraints:
            router += "\n\n必须保留的用户约束：\n" + constraints
        front = f"---\nname: {name}\ndescription: {detail}\nrequires-tools: {','.join(required)}\n"
        if paths:
            if any("\n" in path or "\r" in path for path in paths):
                raise ToolRejected("路径条件须为单行。")
            front += "paths: " + ",".join(paths) + "\n"
        files["SKILL.md"] = front + "---\n" + router + "\n"
        if (len(files) > MAX_FILES or any(len(text.encode()) > MAX_FILE_BYTES for text in files.values())
                or sum(len(text.encode()) for text in files.values()) > MAX_BUNDLE_BYTES
                or findSecrets(json.dumps(files, ensure_ascii=False)) or "\n" in detail or "\r" in detail):
            raise ToolRejected("技能包超预算或包含疑似凭据。")
        hashes = {path: hashlib.sha256(text.encode()).hexdigest() for path, text in sorted(files.items())}
        package = {"hashes": hashes}
        version = digest(package)
        if version == before["version"]:
            raise ToolRejected("候选与当前版本相同，无需重复发布。")
        candidate = {"project": self.memory.projectId, "name": name, "version": version,
                     "base": before["version"], "generation": before["generation"], "source": self.source(entry),
                     "constraints": constraints, "condition": condition}
        # Immutable objects may be left unreferenced after interruption; active never
        # points to a package until an authenticated acceptance receipt is committed.
        with self.database() as db:
            if self._state(db, name) != before:
                raise ToolRejected("技能发布基线发生变化，未登记候选。")
            for path, text in files.items():
                target = self.packages / version / path
                if target.exists():
                    if target.read_bytes() != text.encode():
                        raise ToolRejected("不可变技能版本被修改。")
                else:
                    MemoryStore._publishBytes(target, text.encode())
            self._put(db, "package", package)
            return self._put(db, "candidate", candidate)

    def registerSuite(self, suite: dict[str, Any]) -> str:
        """Called by the operator CLI, never exposed as an agent tool."""
        from .evaluation import validateSuite
        suite = validateSuite(suite, self.memory.cwd)
        with self.database() as db:
            return self._put(db, "suite", suite)

    def issueReport(self, report: dict[str, Any]) -> str:
        """Evaluator-only receipt issuance. The model-facing tool has no such action."""
        with self.database() as db:
            self._get(db, "candidate", report["candidate"])
            self._get(db, "suite", report["suite"])
            return self._put(db, "report", report)

    async def publish(self, candidateId: str, reportId: str) -> dict[str, Any]:
        candidate, report = self.get("candidate", candidateId), self.get("report", reportId)
        suite = self.get("suite", report["suite"])
        from .evaluation import acceptance, frozenValid
        eligible, _ = acceptance(report["trials"], suite, hasBaseline=bool(candidate["base"]))
        if suite.get("evaluation_schema") == 2:
            if not report.get("development_gate") or not report.get("holdout_receipt"):
                raise ToolRejected("开发门槛未通过或缺少独立留出验收。")
            proof = self.get("holdout-result", report.get("holdout_receipt") or "")
            if (not report.get("development_gate") or proof.get("candidate") != candidateId
                    or proof.get("suite") != digest(suite) or proof.get("trials") != digest(report["trials"])):
                raise ToolRejected("缺少开发门槛与独立留出验收绑定证据。")
        self.packageFiles(candidate["version"])
        if (report.get("candidate") != candidateId or not report.get("accepted") or not eligible
                or report.get("suite_digest") != digest(suite) or not frozenValid(suite)
                or report.get("synthetic") and not self.allowSynthetic
                or report.get("project") != self.memory.projectId
                or not await self.sourceValid(candidate["source"])):
            raise ToolRejected("缺少匹配的独立验收，或经验来源已失效。")
        with self.database() as db:
            current = self._state(db, candidate["name"])
            if current.get("candidate") == candidateId and current.get("report") == reportId:
                return current  # Recover an already committed receipt without a second release.
            if current["generation"] != candidate["generation"] or current["version"] != candidate["base"]:
                raise ToolRejected("验收期间技能已更新或回滚，过时候选不得发布。")
            revoked = db.execute("SELECT 1 FROM records WHERE kind='revoked' AND id=?", (candidate["version"],)).fetchone()
            if revoked:
                raise ToolRejected("该技能版本已撤回，须修订后重新验收。")
            release = {"name": candidate["name"], "version": candidate["version"],
                       "generation": current["generation"] + 1, "previous": current["version"],
                       "candidate": candidateId, "report": reportId, "synthetic": report.get("synthetic", False)}
            self._put(db, "release", release)
            release["activation"] = self._put(db, "activation", release)
            db.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (release["name"], json.dumps(release)))
            return release

    async def rollback(self, name: str, *, expectedVersion: str, expectedGeneration: int, reason: str,
                       allowPrevious: bool = True) -> dict[str, Any]:
        before = self.state(name)
        if (not reason.strip() or len(reason) > 500 or findSecrets(reason)
                or before["version"] != expectedVersion or before["generation"] != expectedGeneration):
            raise ToolRejected("回滚须给出当前版本、代次及明确原因。")
        target = before.get("previous") if allowPrevious else None
        previous = next((item for item in reversed(self.records("release"))
                         if item["name"] == name and item["version"] == target), None) if target else None
        if previous:
            source = self.get("candidate", previous["candidate"])["source"]
            if not await self.sourceValid(source):
                previous = None  # A stale/forgotten source must not return via rollback.
            else:
                try:
                    self.packageFiles(previous["version"])
                except (OSError, ValueError, ToolRejected):
                    previous = None
        with self.database() as db:
            if self._state(db, name) != before:
                raise ToolRejected("回滚前版本已变化。")
            value = {**({key: item for key, item in previous.items() if key != "id"} if previous else {"name": name, "version": None}),
                     "generation": expectedGeneration + 1, "previous": None, "reason": reason}
            self._put(db, "rollback", {"from": before, "to": value})
            value["activation"] = self._put(db, "activation", value)
            # A version-keyed authenticated tombstone blocks replay of old acceptance.
            raw = json.dumps({"version": expectedVersion, "reason": reason}, ensure_ascii=False)
            key = db.execute("SELECT value FROM secret").fetchone()[0]
            mac = hmac.new(key, ("revoked" + raw).encode(), hashlib.sha256).hexdigest()
            db.execute("INSERT OR IGNORE INTO records VALUES('revoked',?,?,?)", (expectedVersion, raw, mac))
            db.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (name, json.dumps(value)))
            return value

    async def activeSkills(self) -> list[Skill]:
        if not self.root.exists():
            return []
        states = []
        try:
            with self.database() as db:
                for row in db.execute("SELECT name FROM active").fetchall():
                    try:
                        states.append(self._state(db, row[0]))
                    except ToolRejected:
                        continue
        except (OSError, sqlite3.Error):
            return []
        result = []
        for state in states:
            if not state.get("version") or state.get("synthetic") and not self.allowSynthetic:
                continue
            try:
                candidate = self.get("candidate", state["candidate"])
                report = self.get("report", state["report"])
                if (not report.get("accepted") or report.get("candidate") != state["candidate"]
                        or candidate["version"] != state["version"]
                        or not await self.sourceValid(candidate["source"])):
                    continue
                self.packageFiles(state["version"])
                skills = await loadSkills(self.packages / state["version"])
                for skill in skills:
                    skill["managed"] = {"candidate": state["candidate"], "releaseVersion": state["version"],
                                        "generation": str(state["generation"])}
                    result.append(skill)
            except (OSError, ValueError, ToolRejected):
                continue  # Fail closed for an unavailable or corrupted managed version.
        return result

    async def rollbackAfterInspection(self, name: str, reportId: str) -> dict[str, Any]:
        """Only a matching authenticated external inspection can trigger rollback."""
        report, state = self.get("report", reportId), self.state(name)
        if (report.get("candidate") != state.get("candidate") or report.get("project") != self.memory.projectId
                or report.get("accepted") or report.get("synthetic") and not self.allowSynthetic
                or any(trial["status"] not in {"passed", "failed"} for trial in report["trials"])
                or not any(trial["mode"] == "candidate" and trial["status"] == "failed" for trial in report["trials"])):
            raise ToolRejected("巡检未提供可确认的当前版本失败；环境错误／用量未知不自动回滚。")
        return await self.rollback(name, expectedVersion=state["version"], expectedGeneration=state["generation"],
                                   reason="独立巡检失败，验收回执=" + reportId,
                                   allowPrevious=all(trial["status"] == "passed" for trial in report["trials"]
                                                     if trial["mode"] == "baseline"))


async def offerExperience(memory: MemoryStore, entry: MemoryEntry) -> str | None:
    """Bounded automatic bridge: prepare a draft, never run models/tests or publish."""
    evolution = EvolutionStore(memory)
    if not await evolution.sourceValid(evolution.source(entry)):
        return None
    name = "learned-" + hashlib.sha256(entry.memory.name.encode()).hexdigest()[:16]
    state = evolution.state(name)
    if state.get("candidate") and evolution.get("candidate", state["candidate"])["source"] == evolution.source(entry):
        return None  # Do not replace an evolved workflow with the original template.
    try:
        return await evolution.propose(entry)
    except ToolRejected:
        return None
