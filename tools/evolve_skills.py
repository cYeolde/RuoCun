"""Operator-owned skill acceptance/release worker. Never called implicitly on import."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any

from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.memory.store import MemoryStore
from ruocun.skills.evaluation import runEvaluation
from ruocun.skills.evolution import EvolutionStore
from ruocun.skills.worker import worker
from ruocun.tools.types import ToolRejected


async def run(args: argparse.Namespace) -> Any:
    memory = MemoryStore(args.cwd.resolve(), args.state_root.resolve(), DEFAULT_COMPATIBILITY)
    store = EvolutionStore(memory)
    if args.action == "register":
        file = args.manifest.resolve(strict=True)
        if file.is_relative_to(memory.projectRoot.resolve()):
            raise ValueError("Keep the operator acceptance manifest outside the Agent project workspace")
        return {"suite": store.registerSuite(json.loads(file.read_text(encoding="utf-8")))}
    if args.action == "list":
        return {"candidates": store.records("candidate"), "releases": store.records("release"),
                "rollbacks": store.records("rollback")}
    if args.action == "worker":
        return await worker(store, args.suite, args.output.resolve(), args.max_candidates)
    if args.action == "publish":
        return await store.publish(args.candidate, args.receipt)
    if args.action == "rollback":
        return await store.rollback(args.name, expectedVersion=args.version, expectedGeneration=args.generation, reason=args.reason)
    if args.action == "monitor":
        state = store.state(args.name)
        if not state.get("candidate"):
            raise ValueError("No active version to inspect")
        receipt = await asyncio.to_thread(runEvaluation, store, state["candidate"], args.suite, args.output.resolve())
        report = store.get("report", receipt)
        confirmed_failure = (all(trial["status"] in {"passed", "failed"} for trial in report["trials"])
                             and any(trial["mode"] == "candidate" and trial["status"] == "failed" for trial in report["trials"]))
        return {"receipt": receipt, "reasons": report["reasons"],
                "rollback": await store.rollbackAfterInspection(args.name, receipt) if confirmed_failure else None}
    receipt = await asyncio.to_thread(runEvaluation, store, args.candidate, args.suite, args.output.resolve())
    return {"receipt": receipt, "accepted": store.get("report", receipt)["accepted"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, default=Path(os.environ.get("RUOCUN_STATE_ROOT", str(Path.home() / ".ruocun"))))
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list")
    register = sub.add_parser("register")
    register.add_argument("manifest", type=Path)
    for action in ("evaluate", "worker", "monitor"):
        command = sub.add_parser(action)
        command.add_argument("--suite", required=True)
        command.add_argument("--output", type=Path, required=True)
        if action == "evaluate":
            command.add_argument("--candidate", required=True)
        elif action == "worker":
            command.add_argument("--max-candidates", type=int, default=1)
        else:
            command.add_argument("--name", required=True)
    publish = sub.add_parser("publish")
    publish.add_argument("--candidate", required=True)
    publish.add_argument("--receipt", required=True)
    rollback = sub.add_parser("rollback")
    for field in ("name", "version", "reason"):
        rollback.add_argument("--" + field, required=True)
    rollback.add_argument("--generation", type=int, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(run(args)), ensure_ascii=False, indent=2))
    except (ToolRejected, ValueError, OSError) as error:
        parser.exit(1, str(error) + "\n")


if __name__ == "__main__":
    main()
