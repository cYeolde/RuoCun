"""记录一个会话中每次实际模型请求的用量、归属轮次和人民币估算。"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from enum import IntFlag
from pathlib import Path
from time import time
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from .cost import Prices, pricesFor
from .official_pricing import is_official, model_family, official_prices
from .sqlite_port import connect_database

if TYPE_CHECKING:
    import sqlite3

def _counter(*values: object) -> tuple[int | None, bool]:
    """空字段没有提供证据。任何负数、超范围、非整数或相互冲突的别名均不可采信。"""
    result: int | None = None
    for value in values:
        if value is None:
            continue
        if type(value) is not int or not 0 <= value < 2 ** 63 or (result is not None and result != value):
            return None, True
        result = value
    return result, False


class _Conflict(IntFlag):
    NONE = 0
    PROMPT = 1
    OUTPUT = 2
    CACHE = 4
    TOTAL = 8


@dataclass(frozen=True)
class _Usage:
    prompt: int | None = None
    output: int | None = None
    hit: int | None = None
    miss: int | None = None
    total: int | None = None
    conflict: _Conflict = _Conflict.NONE


def _counts(raw: Mapping[str, object], prior: _Usage = _Usage()) -> _Usage:
    """相同请求的重复回包可补全缺项；发生矛盾时只撤销依赖该字段的统计。"""
    issues = prior.conflict
    prompt, bad_prompt = _counter(prior.prompt, raw.get("prompt_tokens"), raw.get("input_tokens"))
    output, bad_output = _counter(prior.output, raw.get("completion_tokens"), raw.get("output_tokens"))
    details = [raw.get("prompt_tokens_details"), raw.get("input_tokens_details")]
    hit, bad_hit = _counter(prior.hit, raw.get("prompt_cache_hit_tokens"),
                            *(detail.get("cached_tokens") for detail in details if isinstance(detail, Mapping)))
    miss, bad_miss = _counter(prior.miss, raw.get("prompt_cache_miss_tokens"))
    total, bad_total = _counter(prior.total, raw.get("total_tokens"))
    if prompt is None and not bad_prompt and hit is not None and miss is not None:
        prompt, bad_prompt = _counter(hit + miss)
    if prompt is not None and miss is not None:
        hit, disagreement = _counter(hit, prompt - miss)
        bad_hit |= disagreement
    if prompt is not None and output is not None and total is not None:
        bad_total |= prompt + output != total
    if bad_prompt:
        issues |= _Conflict.PROMPT
    if bad_output:
        issues |= _Conflict.OUTPUT
    if bad_hit or bad_miss or (hit is not None and prompt is not None and hit > prompt):
        issues |= _Conflict.CACHE
    if bad_total:
        issues |= _Conflict.TOTAL
    if issues & _Conflict.PROMPT:
        prompt = None
    if issues & _Conflict.OUTPUT:
        output = None
    if issues & (_Conflict.PROMPT | _Conflict.CACHE):
        hit = miss = None
    if issues & _Conflict.TOTAL:
        total = None
    return _Usage(prompt, output, hit, miss, total, issues)


def cache_counts(usage: Mapping[str, object]) -> tuple[int, int] | None:
    """返回可信的（命中、完整输入）token 数，供账本以外的缓存诊断共用。"""
    counts = _counts(usage)
    if counts.hit is None or counts.prompt is None:
        return None
    return counts.hit, counts.prompt


def _amount(usage: _Usage, prices: Prices | None) -> str | None:
    if prices is None or usage.conflict or usage.prompt is None or usage.output is None:
        return None
    if usage.hit is None and usage.prompt:
        return None
    hit = usage.hit or 0
    cost = (hit * Decimal(str(prices["inputHit"])) +
            (usage.prompt - hit) * Decimal(str(prices["inputMiss"])) +
            usage.output * Decimal(str(prices["output"]))) / 1_000_000
    return str(cost)


class UsageLedger:
    """每个会话使用自己的 SQLite 文件。请求 ID 幂等，连接由发起操作的线程开关。"""

    def __init__(self, path: Path, *, legacy: bool = False) -> None:
        if os.name == "nt":
            # SQLite 为写事务另建 -journal；使用项目已有的本地长路径形式给后缀留出空间。
            from ..platform.windows.durable_file import local_path
            path = local_path(path)
        self.path = path
        self._owner = uuid4().hex
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, 1}:
                raise ValueError("此用量账本的版本暂不受支持")
            db.execute("CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS turns (turn TEXT PRIMARY KEY, group_id TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, turn TEXT, owner TEXT NOT NULL, started INTEGER NOT NULL, finished INTEGER,
                official INTEGER NOT NULL, family TEXT, served_family TEXT, server_time INTEGER,
                bad_time INTEGER NOT NULL DEFAULT 0, hit_rate REAL, miss_rate REAL, output_rate REAL,
                state TEXT NOT NULL DEFAULT 'pending', prompt INTEGER, output INTEGER, hit INTEGER, miss INTEGER, total INTEGER,
                conflict INTEGER NOT NULL DEFAULT 0, price_source TEXT, amount TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS attempts_turn ON attempts(turn)")
            db.execute("""CREATE TABLE IF NOT EXISTS attempt_sources (
                attempt TEXT NOT NULL, turn TEXT NOT NULL, PRIMARY KEY(attempt, turn))""")
            db.execute("CREATE INDEX IF NOT EXISTS sources_turn ON attempt_sources(turn, attempt)")
            db.execute("INSERT OR IGNORE INTO settings VALUES ('legacy', ?)", (int(legacy),))
            self._legacy = bool(db.execute("SELECT value FROM settings WHERE name='legacy'").fetchone()[0])
            db.execute("PRAGMA user_version=1")

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        # Windows 启动器须先验证并绑定发行版 DLL；只有实际打开账本时才能加载 sqlite3。
        import sqlite3

        with closing(connect_database(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()

    @staticmethod
    def _remember(db: sqlite3.Connection, turn: str) -> str:
        db.execute("INSERT OR IGNORE INTO turns (turn, group_id) VALUES (?, ?)", (turn, turn))
        return str(db.execute("SELECT group_id FROM turns WHERE turn=?", (turn,)).fetchone()[0])

    def remember_turn(self, turn: str) -> None:
        """turn 由会话入口生成，只传标识符。接纳时间由插入顺序确定。"""
        with self._connection(write=True) as db:
            self._remember(db, turn)

    def combine_turns(self, turns: list[str]) -> None:
        """同一边界接纳的消息共享一次用量；已发请求的历史轮次不能再归并。"""
        if len(turns) < 2:
            return
        with self._connection(write=True) as db:
            groups = list(dict.fromkeys(self._remember(db, turn) for turn in turns))
            if len(groups) == 1:
                return
            final = turns[-1]
            marks = ",".join("?" for _ in groups)
            if (db.execute(f"SELECT 1 FROM attempts WHERE turn IN ({marks}) LIMIT 1", groups).fetchone()
                    or db.execute(f"SELECT 1 FROM attempt_sources WHERE turn IN ({marks}) LIMIT 1", groups).fetchone()):
                raise ValueError("已有请求归属的轮次不能再合并")
            db.execute(f"UPDATE turns SET group_id=? WHERE group_id IN ({marks})", [final, *groups])

    def recent_turns(self, limit: int = 5) -> list[str]:
        with self._connection() as db:
            return [str(row[0]) for row in db.execute(
                "SELECT group_id FROM turns GROUP BY group_id ORDER BY MAX(rowid) DESC LIMIT ?", (max(0, limit),))]

    def latest_turn(self) -> str | None:
        rows = self.recent_turns(1)
        return rows[0] if rows else None

    def recover_pending(self) -> None:
        """独占接管会话后调用。前一所有者的未决费用未知，晚到的回包可以继续补记。"""
        with self._connection(write=True) as db:
            db.execute("UPDATE attempts SET state='unknown' WHERE state='pending' AND owner<>?", (self._owner,))

    def begin_attempt(self, turn: str | None, model: str, base_url: str, *, shared_turns: tuple[str, ...] = ()) -> str:
        official = is_official(base_url)
        family = model_family(model) if official else None
        rates = None if official else pricesFor(model)
        attempt = uuid4().hex
        with self._connection(write=True) as db:
            owners = (() if turn is None else (turn,)) + shared_turns
            groups = list(dict.fromkeys(self._remember(db, owner) for owner in owners))
            group = groups[0] if len(groups) == 1 else None
            db.execute("""INSERT INTO attempts
                (id, turn, owner, started, official, family, hit_rate, miss_rate, output_rate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (attempt, group, self._owner, int(time()), int(official), family,
                 rates["inputHit"] if rates else None, rates["inputMiss"] if rates else None,
                 rates["output"] if rates else None))
            if len(groups) > 1:
                db.executemany("INSERT INTO attempt_sources VALUES (?, ?)", ((attempt, owner) for owner in groups))
        return attempt

    def finish_attempt(self, attempt_id: str, usage: Mapping[str, object] | None, *,
                       rejected: bool = False, server_time: int | None = None, served_model: str | None = None) -> None:
        with self._connection(write=True) as db:
            row = db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if row is None:
                raise KeyError("未登记的用量请求")
            ended = int(time()) if row["finished"] is None else int(row["finished"])
            if not usage:
                if row["state"] in {"pending", "unknown"}:
                    state = "rejected" if rejected else "unknown"
                    db.execute("UPDATE attempts SET state=?, finished=? WHERE id=?", (state, ended, attempt_id))
                return
            prior = _Usage(row["prompt"], row["output"], row["hit"], row["miss"], row["total"], _Conflict(row["conflict"]))
            counts = _counts(usage, prior)
            served_family = row["served_family"]
            stamp, bad_stamp = _counter(row["server_time"], server_time)
            bad_stamp |= bool(row["bad_time"])
            prices: Prices | None
            if row["official"]:
                if served_model:
                    actual = model_family(served_model) or "unknown"
                    served_family = actual if served_family in (None, actual) else "conflict"
                source, prices = official_prices(served_family or row["family"], row["started"], ended, stamp)
                if bad_stamp:
                    source, prices = "unknown-time", None
            else:
                source = "compatibility"
                prices = {"inputHit": row["hit_rate"], "inputMiss": row["miss_rate"], "output": row["output_rate"]}
            db.execute("""UPDATE attempts SET state='reported', finished=?, served_family=?, server_time=?, bad_time=?,
                prompt=?, output=?, hit=?, miss=?, total=?, conflict=?, price_source=?, amount=? WHERE id=?""",
                (ended, served_family, stamp, int(bad_stamp), counts.prompt, counts.output, counts.hit, counts.miss,
                 counts.total, int(counts.conflict), source,
                 _amount(counts, prices), attempt_id))

    def summary(self, turn: str | None) -> dict[str, object]:
        """None 包含整个会话；指定任何一个合并前的轮次也能查回同一条共享记录。"""
        return self._summary(turn, "turn" if turn is not None else "session")

    def maintenance_summary(self) -> dict[str, object]:
        return self._summary(None, "maintenance")

    def shared_summary(self) -> dict[str, object]:
        """多个已独立计价的旧轮次共同触发的新请求，补记一次金额并保留各来源。"""
        return self._summary(None, "shared")

    def _summary(self, turn: str | None, scope: Literal["turn", "session", "maintenance", "shared"]) -> dict[str, object]:
        with self._connection() as db:
            group = None if turn is None else db.execute("SELECT group_id FROM turns WHERE turn=?", (turn,)).fetchone()
            group_id = group[0] if group else turn
            shared = db.execute("SELECT COUNT(*) FROM turns WHERE group_id=?", (group_id,)).fetchone()[0] if turn else 0
            shared_request = "EXISTS(SELECT 1 FROM attempt_sources WHERE attempt=attempts.id)"
            clauses = {"session": "", "turn": "WHERE turn=?", "shared": "WHERE " + shared_request,
                       "maintenance": "WHERE turn IS NULL AND NOT " + shared_request}
            args = (group_id,) if scope == "turn" else ()
            row = db.execute("""SELECT COUNT(*) AS attempts, COUNT(*) FILTER(WHERE state='rejected') AS rejected,
                COUNT(*) FILTER(WHERE state='pending') AS pending, COUNT(*) FILTER(WHERE state='unknown') AS unknown,
                COUNT(*) FILTER(WHERE state IN ('unknown','reported') AND amount IS NULL) AS missing,
                COUNT(amount) AS priced, SUM(CAST(amount AS REAL)) AS amount,
                COUNT(hit) FILTER(WHERE prompt IS NOT NULL) AS covered,
                COALESCE(SUM(hit) FILTER(WHERE prompt IS NOT NULL),0) AS hits,
                COALESCE(SUM(prompt) FILTER(WHERE hit IS NOT NULL),0) AS cache_inputs,
                COALESCE(SUM(prompt),0) AS inputs, COALESCE(SUM(output),0) AS outputs,
                COUNT(amount) FILTER(WHERE price_source='official-peak') AS peak,
                COUNT(amount) FILTER(WHERE price_source='official-offpeak') AS offpeak,
                COUNT(amount) FILTER(WHERE price_source='compatibility') AS compat
                FROM attempts """ + clauses[scope], args).fetchone()
            if scope == "turn":
                jointly_owned = db.execute("""SELECT COUNT(*) FROM attempt_sources
                    JOIN attempts ON attempts.id = attempt_sources.attempt
                    WHERE attempt_sources.turn=? AND attempts.state<>'rejected'""", (group_id,)).fetchone()[0]
            elif scope == "session":
                jointly_owned = db.execute("SELECT COUNT(*) FROM attempts WHERE state<>'rejected' AND " +
                                           shared_request).fetchone()[0]
            else:
                jointly_owned = row["attempts"] - row["rejected"] if scope == "shared" else 0
        legacy = self._legacy and (scope == "session" or (scope == "turn" and group is None))
        count = row["attempts"] - row["rejected"]
        amount = row["amount"] if row["priced"] else None if count or legacy or jointly_owned else 0.0
        return {
            "costCNY": amount, "cachePercent": row["hits"] * 100 / row["cache_inputs"] if row["cache_inputs"] else None,
            "knownCacheRequests": row["covered"], "requestCount": count, "missingCostRequests": row["missing"],
            "pendingRequests": row["pending"], "rejectedRequests": row["rejected"], "unknownRequests": row["unknown"],
            "cacheHitTokens": row["hits"], "cacheInputTokens": row["cache_inputs"],
            "inputTokens": row["inputs"], "outputTokens": row["outputs"], "legacyPartial": legacy,
            "officialCostRequests": row["peak"] + row["offpeak"], "peakCostRequests": row["peak"],
            "offPeakCostRequests": row["offpeak"], "compatibilityCostRequests": row["compat"], "sharedInputs": shared,
            "sharedCostRequests": jointly_owned,
        }
