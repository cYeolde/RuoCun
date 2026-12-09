"""Task-wide durable reservations. No lease expires into free money.

Prices and provider token envelopes are operator-owned contracts, not inferred
current prices. Unknown bills block new requests until explicit reconciliation.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Iterator

from ..evaluation.metrics import tokenCost, validatePrices
from ..hooks.policy import _private_file

CONFIG_ENV = "RUOCUN_TASK_BUDGET_CONFIG"
_owners: dict[tuple[int, str], tuple[str, Any]] = {}
_owner_lock = threading.Lock()


class TaskBudgetError(RuntimeError):
    pass


class TaskBudgetUnknown(TaskBudgetError):
    pass


def _file_lock(stream: Any, *, unlock: bool = False) -> None:
    if os.name == "nt":
        msvcrt = importlib.import_module("msvcrt")
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK if unlock else msvcrt.LK_NBLCK, 1)
    else:
        fcntl = importlib.import_module("fcntl")
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN if unlock else fcntl.LOCK_EX | fcntl.LOCK_NB)


class TaskBudget:
    def __init__(self, file: Path, workspace: Path | None = None) -> None:
        _private_file(file, workspace or Path.cwd())
        self.config: dict[str, Any] = json.loads(file.read_text("utf-8"))
        validatePrices(self.config["price_book"], require_bounds=True)
        statuses = self.config.get("unbilled_http_statuses", [])
        if not isinstance(statuses, list) or any(type(code) is not int or not 400 <= code <= 599 for code in statuses):
            raise TaskBudgetError("免计费状态必须是供应商明确约定的 HTTP 错误码，网络异常不能自动免计费。")
        task = self.config.get("task_id", "")
        if not isinstance(task, str) or not task or len(task) > 120:
            raise TaskBudgetError("任务预算需要固定 task_id。")
        self.maximum = int((Decimal(str(self.config["limit_cny"])) * 1_000_000).to_integral_value(rounding=ROUND_FLOOR))
        if not 0 < self.maximum < 2**60:
            raise TaskBudgetError("任务预算必须是有限的正金额。")
        self.signature = hashlib.sha256(json.dumps(self.config, sort_keys=True, allow_nan=False).encode()).hexdigest()
        key = hashlib.sha256(task.encode()).hexdigest()
        self.root = file.resolve().parent / "task-budgets" / key
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.db = self.root / "ledger.sqlite3"
        if not self.db.exists():
            try:
                fd = os.open(self.db, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
            except FileExistsError:
                pass
        _private_file(self.db, workspace or Path.cwd())
        with self.transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS config(digest TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,owner TEXT,model TEXT,reserved INTEGER,"
                       "cost INTEGER,status TEXT,usage TEXT,reason TEXT)")
            row = db.execute("SELECT digest FROM config").fetchone()
            if row is None:
                db.execute("INSERT INTO config VALUES(?)", (self.signature,))
            elif row[0] != self.signature:
                raise TaskBudgetError("任务预算或价格版本已改变；原账本不能重新计零，须先核实旧任务。")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.db, timeout=30)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def owner(self) -> str:
        key = (os.getpid(), str(self.root))
        with _owner_lock:
            if key not in _owners:
                token = secrets.token_hex(24)
                fd = os.open(self.root / (token + ".owner"), os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
                stream = os.fdopen(fd, "r+b", buffering=0)
                stream.write(b"0")
                _file_lock(stream)
                _owners[key] = (token, stream)  # OS releases on process exit; retain throughout this task/process.
            return _owners[key][0]

    def _dead(self, owner: str) -> bool:
        try:
            with (self.root / (owner + ".owner")).open("r+b", buffering=0) as stream:
                try:
                    _file_lock(stream)
                except OSError:
                    return False
                _file_lock(stream, unlock=True)
                return True
        except OSError:
            return True  # Cannot verify a former owner; hold its reservation and stop new spending.

    def reserve(self, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        model = body.get("model")
        rate = self.config["price_book"]["models"].get(model)
        if not isinstance(rate, dict):
            raise TaskBudgetError("当前模型没有任务预算价格／额度契约，未发送请求。")
        maximum_input, maximum_output = rate.get("max_input_tokens"), rate.get("max_output_tokens")
        if any(type(n) is not int or n <= 0 for n in (maximum_input, maximum_output)):
            raise TaskBudgetError("严格预算需要供应商输入上限和输出上限契约。")
        fields = [name for name in ("max_tokens", "max_completion_tokens", "max_output_tokens") if name in body]
        if (len(fields) != 1 or type(body[fields[0]]) is not int or body[fields[0]] <= 0
                or body[fields[0]] > maximum_output
                or type(body.get("n", 1)) is not int or body.get("n", 1) != 1
                or any(key in body for key in ("audio", "web_search_options", "service_tier", "prediction"))
                or body.get("modalities", ["text"]) != ["text"]
                or any(tool.get("type") != "function" for tool in body.get("tools", []))):
            raise TaskBudgetError("请求包含未定价的多候选／内置工具或没有明确输出上限，未发送。")
        def plain(value: Any) -> bool:
            if isinstance(value, list):
                return all(plain(item) for item in value)
            if isinstance(value, dict):
                if value.get("type") in {"image_url", "input_image", "input_audio", "audio", "file", "input_file", "video"}:
                    return False
                return all(plain(item) for item in value.values())
            return True
        if not plain(body):
            raise TaskBudgetError("多模态及额外计费暂未纳入严格预算契约，未发送。")
        frozen = dict(body)
        reservation = tokenCost({"prompt_tokens": maximum_input, "prompt_cache_hit_tokens": 0,
                                 "completion_tokens": frozen[fields[0]]}, rate)
        assert reservation is not None
        identity, owner = secrets.token_hex(24), self.owner()
        blocked = insufficient = False
        with self.transaction() as db:
            for request, prior_owner in db.execute("SELECT id,owner FROM requests WHERE status='pending'").fetchall():
                if prior_owner != owner and self._dead(prior_owner):
                    db.execute("UPDATE requests SET status='unknown',reason='OwnerNotConfirmed' WHERE id=?", (request,))
            blocked = db.execute("SELECT 1 FROM requests WHERE status='unknown'").fetchone() is not None
            committed = db.execute("SELECT COALESCE(SUM(CASE WHEN status='settled' THEN cost ELSE reserved END),0) FROM requests").fetchone()[0]
            if not blocked and committed + reservation <= self.maximum:
                db.execute("INSERT INTO requests VALUES(?,?,?,?,NULL,'pending',NULL,'')",
                           (identity, owner, model, reservation))
            elif not blocked:
                insufficient = True
                db.execute("INSERT INTO requests VALUES(?,?,?,?,?,'rejected',?,'preflight-budget-denied')",
                           (identity, owner, model, 0, 0, json.dumps({"prompt_tokens": 0, "completion_tokens": 0,
                            "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 0})))
        if blocked:
            raise TaskBudgetUnknown("任务存在未确认费用，保留预留额；请先核实，未发送新请求。")
        if insufficient:
            raise TaskBudgetError("共享任务预算余额不足以预留本次请求的最大费用，未发送。")
        return identity, frozen

    def settle(self, identity: str, usage: dict[str, Any] | None, reason: str = "", *, unbilled: bool = False) -> None:
        unknown = False
        with self.transaction() as db:
            row = db.execute("SELECT model,reserved,status,cost FROM requests WHERE id=?", (identity,)).fetchone()
            if row is None:
                raise TaskBudgetUnknown("未找到费用预留，停止新增请求。")
            if row[2] == "settled":
                return
            rate = self.config["price_book"]["models"][row[0]]
            cost = 0 if unbilled else tokenCost(usage or {}, rate)
            if cost is not None and usage is not None:
                detail = usage.get("prompt_tokens_details")
                detail = detail if isinstance(detail, dict) else {}
                hit = usage.get("prompt_cache_hit_tokens", detail.get("cached_tokens", 0))
                usage = {**usage, "prompt_cache_hit_tokens": hit,
                         "prompt_cache_miss_tokens": usage["prompt_tokens"] - hit}
            within = (cost is not None and cost <= row[1] and usage is not None
                      and usage.get("prompt_tokens", 0) <= rate["max_input_tokens"]
                      and usage.get("completion_tokens", 0) <= rate["max_output_tokens"])
            unknown = not (unbilled or within)
            db.execute("UPDATE requests SET cost=?,status=?,usage=?,reason=? WHERE id=?",
                       (cost, "unknown" if unknown else "settled", json.dumps(usage), reason, identity))
        if unknown:
            raise TaskBudgetUnknown("费用缺失或超出供应商额度契约，已保留预留额并暂停新增请求。")

    def status(self) -> dict[str, Any]:
        with self.transaction() as db:
            for identity, owner in db.execute("SELECT id,owner FROM requests WHERE status='pending'").fetchall():
                if self._dead(owner):
                    db.execute("UPDATE requests SET status='unknown',reason='OwnerNotConfirmed' WHERE id=?", (identity,))
            rows = [dict(zip(("id", "model", "reserved_micro_cny", "cost_micro_cny", "status", "usage", "reason"), row))
                    for row in db.execute("SELECT id,model,reserved,cost,status,usage,reason FROM requests ORDER BY rowid")]
        return {"task_id": self.config["task_id"], "price_version": self.config["price_book"]["version"],
                "maximum_micro_cny": self.maximum, "requests": rows,
                "settled_micro_cny": sum(row["cost_micro_cny"] for row in rows if row["status"] == "settled"),
                "held_micro_cny": sum(row["reserved_micro_cny"] for row in rows if row["status"] != "settled")}

    def reconcile(self, identity: str, receipt: Path) -> None:
        """Operator-only reconciliation from an external provider receipt; never auto-retry."""
        _private_file(receipt, Path.cwd())
        raw = receipt.read_bytes()
        proof = json.loads(raw)
        if proof.get("request_id") != identity or not isinstance(proof.get("provider_receipt"), str) or not proof["provider_receipt"]:
            raise TaskBudgetError("核账凭证必须绑定原请求与供应商回执。")
        with self.transaction() as db:
            row = db.execute("SELECT model,owner,status FROM requests WHERE id=?", (identity,)).fetchone()
            if row is None or row[2] == "settled" or row[2] == "pending" and not self._dead(row[1]):
                raise TaskBudgetError("只能核实未知费用或已失去所有者的预留，不能修改已结算费用。")
            if proof.get("model") != row[0]:
                raise TaskBudgetError("费用核实模型不匹配。")
            usage = proof.get("usage")
            cost = tokenCost(usage, self.config["price_book"]["models"][row[0]]) if isinstance(usage, dict) else None
            if cost is None:
                raise TaskBudgetError("核账凭证缺少完整用量；不能把未知费用当零。")
            db.execute("CREATE TABLE IF NOT EXISTS reconciliations(request TEXT,receipt_digest TEXT,provider_ref TEXT)")
            db.execute("INSERT INTO reconciliations VALUES(?,?,?)",
                       (identity, hashlib.sha256(raw).hexdigest(), proof["provider_receipt"]))
            db.execute("UPDATE requests SET status='settled',cost=?,usage=?,reason='operator-reconciled' WHERE id=?",
                       (cost, json.dumps(usage), identity))


def bindTaskBudget(directory: Path, env: dict[str, str], workspace: Path) -> None:
    """Bind before first paid call; resuming without the env flag restores the original ledger."""
    file = directory / "task-budget-binding.json"
    saved = json.loads(file.read_text("utf-8")) if file.exists() else None
    configured = env.get(CONFIG_ENV)
    if saved is not None:
        if configured is not None and str(Path(configured).resolve()) != saved["config"]:
            raise TaskBudgetError("恢复会话不能更换共享任务预算。")
        configured = saved["config"]
    if not configured:
        return
    budget = TaskBudget(Path(configured), workspace)
    material = {"config": str(Path(configured).resolve()), "signature": budget.signature}
    if saved is not None and saved != material:
        raise TaskBudgetError("恢复会话的共享任务预算版本已变化，停止新增费用。")
    if saved is None:
        if os.name == "nt":
            from ..platform.windows.durable_file import atomic_publish, local_path
            atomic_publish(local_path(file), json.dumps(material).encode(), require_durability=True)
        else:
            fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(material, stream)
                stream.flush()
                os.fsync(stream.fileno())
            descriptor = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    env[CONFIG_ENV] = material["config"]


def inheritTaskBudget(source: Path, target: Path, workspace: Path) -> None:
    if not (source / "task-budget-binding.json").exists():
        return
    env: dict[str, str] = {}
    bindTaskBudget(source, env, workspace)
    bindTaskBudget(target, env, workspace)
