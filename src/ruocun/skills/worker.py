"""Bounded operator worker with durable job intent and no automatic unknown retry."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ..memory.coordination import memoryLease
from ..tools.types import ToolRejected
from .evaluation import runEvaluation
from .evolution import EvolutionStore


async def worker(store: EvolutionStore, suite: str, output: Path, maximum: int) -> list[dict[str, Any]]:
    if not 1 <= maximum <= 2:
        raise ValueError("Each worker invocation accepts at most two candidates")
    contract = store.get("suite", suite)
    if contract.get("synthetic") and not store.allowSynthetic:
        raise ValueError("Synthetic suites may be evaluated but never auto-published by a production worker")
    result: list[dict[str, Any]] = []
    attempted = 0
    # This long job lock is distinct from short publication/database leases.
    with memoryLease(store.root, name=".worker.lock", blocking=False):
        for candidate in store.records("candidate"):
            if attempted >= maximum:
                break
            state = store.state(candidate["name"])
            if state.get("candidate") == candidate["id"]:
                continue
            if state["version"] != candidate["base"] or state["generation"] != candidate["generation"]:
                continue
            if not await store.sourceValid(candidate["source"]):
                continue
            reports = [item for item in store.records("report")
                       if item["candidate"] == candidate["id"] and item["suite"] == suite]
            if reports and not reports[-1]["accepted"]:
                continue  # Terminal rejection must not starve later candidates.
            job = {"candidate": candidate["id"], "suite": suite}
            with store.database() as db:
                from .package import digest
                already = db.execute("SELECT 1 FROM records WHERE kind='job' AND id=?", (digest(job),)).fetchone()
                if not reports and not already:
                    store._put(db, "job", job)  # Persist intent before consuming execution budget.
            if reports:
                report = reports[-1]
                receipt = report["id"]
            elif already:
                result.append({"candidate": candidate["id"], "status": "outcome_unknown", "retry": False})
                continue
            else:
                attempted += 1
                receipt = await asyncio.to_thread(runEvaluation, store, candidate["id"], suite, output / candidate["id"])
                report = store.get("report", receipt)
            if report["accepted"]:
                try:
                    release = await store.publish(candidate["id"], receipt)
                    result.append({"candidate": candidate["id"], "status": "released", "release": release})
                except ToolRejected as error:
                    result.append({"candidate": candidate["id"], "status": "not_released", "reason": str(error)})
            else:
                result.append({"candidate": candidate["id"], "status": "rejected", "receipt": receipt})
    return result
