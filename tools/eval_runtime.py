"""Explicit operator-only full Runtime evaluation; paid requests require a configured account."""

import argparse
import json
import os
from pathlib import Path

from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.evaluation.runtime import registerRuntimeSuite, runRuntimeEvaluation
from ruocun.memory.store import MemoryStore
from ruocun.skills.evolution import EvolutionStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cwd", type=Path, required=True)
    parser.add_argument("--state-root", type=Path, default=Path(os.environ.get("RUOCUN_STATE_ROOT", str(Path.home() / ".ruocun"))))
    sub = parser.add_subparsers(dest="action", required=True)
    register = sub.add_parser("register")
    register.add_argument("manifest", type=Path)
    run = sub.add_parser("run")
    run.add_argument("--suite", required=True)
    run.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    store = EvolutionStore(MemoryStore(args.cwd.resolve(), args.state_root.resolve(), DEFAULT_COMPATIBILITY))
    if args.action == "register":
        if args.manifest.resolve().is_relative_to(args.cwd.resolve()):
            parser.error("Keep the acceptance manifest outside the task workspace")
        result = {"suite": registerRuntimeSuite(store, json.loads(args.manifest.read_text("utf-8")))}
    else:
        receipt = runRuntimeEvaluation(store, args.suite, args.output.resolve())
        report = store.get("runtime-report", receipt)
        result = {"receipt": receipt, "accepted": report["accepted"], "synthetic": report["synthetic"],
                  "reasons": report["reasons"]}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
