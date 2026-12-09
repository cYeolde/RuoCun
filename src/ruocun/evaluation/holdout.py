"""Consume exposure before running holdout; crashes never refund a secret test."""

from __future__ import annotations

import secrets
from typing import Any

from ..memory.learning import taskFingerprint
from ..skills.package import digest
from ..tools.types import ToolRejected


def caseIdentity(case: dict[str, Any], suite: dict[str, Any]) -> str:
    # Changing a case ID, model, price book or suite wrapper does not refresh exposure.
    inputs = [(item["path"], suite["frozen_files"][item["file"]]) for item in case.get("inputs", [])]
    identity = {"prompt": taskFingerprint(case["prompt"]), "inputs": sorted(inputs),
                "task_tree": case.get("task_tree", suite.get("task_tree", [suite["repository"], suite["commit"]]))}
    if case.get("initial_deletions"):
        identity["initial_deletions"] = sorted(case["initial_deletions"])
    if case.get("execution_directory", ".") != ".":
        identity["execution_directory"] = case["execution_directory"]
    # Explicit defaults must not refresh exposure for an equivalent legacy case.
    # Treat missing/false conservatively as one identity; true executable inputs
    # have a distinct effect and are bound separately.
    executable = sorted(item["path"] for item in case.get("inputs", []) if item.get("executable") is True)
    if executable:
        identity["executable_inputs"] = executable
    return digest(identity)


def claim(store: Any, suite: dict[str, Any], candidate: str) -> str:
    cases = [caseIdentity(case, suite) for case in suite["cases"] if case["split"] == "holdout"]
    if len(set(cases)) != len(cases):
        raise ToolRejected("留出集有重复案例，不能多次消耗同一道题。")
    limit = suite.get("max_holdout_exposures", 1)
    ticket = secrets.token_hex(32)
    with store.database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS holdout_exposures(case_id TEXT PRIMARY KEY,used INTEGER,maximum INTEGER)")
        for identity in cases:
            row = db.execute("SELECT used,maximum FROM holdout_exposures WHERE case_id=?", (identity,)).fetchone()
            if row is not None and row[0] >= min(row[1], limit):
                raise ToolRejected("留出题曝光次数已耗尽；重命名套件不能重置，请换独立新题。")
        for identity in cases:
            db.execute("INSERT INTO holdout_exposures VALUES(?,1,?) ON CONFLICT(case_id) DO UPDATE SET "
                       "used=used+1,maximum=MIN(maximum,excluded.maximum)", (identity, limit))
        store._put(db, "holdout-intent", {"ticket": ticket, "candidate": candidate,
                                         "cases": cases, "suite": digest(suite)})
    return ticket


def beginJob(store: Any, kind: str, identity: dict[str, Any]) -> None:
    with store.database() as db:
        key = digest(identity)
        if db.execute("SELECT 1 FROM records WHERE kind=? AND id=?", (kind, key)).fetchone():
            raise ToolRejected("同一版本／协议已有评测执行意图；请核实原结果，不自动重跑未知任务。")
        store._put(db, kind, identity)


def seal(store: Any, ticket: str, candidate: str, suite: dict[str, Any], trials: list[dict[str, Any]]) -> str:
    with store.database() as db:
        intents = [store._get(db, "holdout-intent", identity) for identity, in
                   db.execute("SELECT id FROM records WHERE kind='holdout-intent'").fetchall()]
        matching = [item for item in intents if item["ticket"] == ticket]
        if len(matching) != 1 or matching[0]["candidate"] != candidate or matching[0]["suite"] != digest(suite):
            raise ToolRejected("留出验收票据不匹配。")
        proof = {"ticket": ticket, "candidate": candidate, "suite": digest(suite), "trials": digest(trials)}
        existing = [store._get(db, "holdout-result", identity) for identity, in
                    db.execute("SELECT id FROM records WHERE kind='holdout-result'").fetchall()]
        if any(item["ticket"] == ticket and item != proof for item in existing):
            raise ToolRejected("同一留出票据不能签发不同结果。")
        return str(store._put(db, "holdout-result", proof))


def publicReport(report: dict[str, Any]) -> dict[str, Any]:
    """Detailed holdout evidence remains operator-owned; public feedback is aggregate only."""
    withheld = [row for row in report["trials"] if row["split"] == "holdout"]
    metrics = {key: value for key, value in report.get("metrics", {}).items() if key != "paired"}
    if "modes" in metrics:
        public_cases = {row["case"] for row in report["trials"] if row["split"] == "development"}
        metrics["modes"] = {mode: {**values, "cases": {key: value for key, value in values.get("cases", {}).items()
                                                       if key in public_cases}} for mode, values in metrics["modes"].items()}
    return {**report, **({"metrics": metrics} if metrics else {}),
            "trials": [row for row in report["trials"] if row["split"] != "holdout"],
            "holdout": {"trials": len(withheld), "passed": sum(row["status"] == "passed" for row in withheld),
                        "details_withheld": True}}
