"""Operator-only Trace extraction and case assembly. This command never calls a model."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ruocun.evaluation.replay_baseline import capture_baseline, publish, read_json
from ruocun.evaluation.replay_extract import compile_cases, extract_trace
from ruocun.evaluation.runtime import validateRuntimeSuite


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    baseline = actions.add_parser("baseline", help="在任务执行前冻结初始工作树")
    baseline.add_argument("--cwd", type=Path, required=True)
    baseline.add_argument("--output", type=Path, required=True)
    extract = actions.add_parser("extract", help="从 /export --json 的完整原始归档提取案例草稿")
    extract.add_argument("--trace", type=Path, required=True)
    extract.add_argument("--output", type=Path, required=True)
    contract = actions.add_parser("contracts", help="生成待填写的独立验收契约，不从旧答案生成判分器")
    contract.add_argument("--drafts", type=Path, nargs="+", required=True)
    contract.add_argument("--output", type=Path, required=True)
    assemble = actions.add_parser("assemble", help="核对来源、初始状态及验收契约，生成 Runtime manifest")
    assemble.add_argument("--template", type=Path, required=True)
    assemble.add_argument("--contracts", type=Path, required=True)
    assemble.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "baseline":
            result = capture_baseline(args.cwd, args.output.resolve())
            summary = {"baseline": str(args.output / "baseline.json"), "id": result["id"]}
        elif args.action == "extract":
            result = extract_trace(args.trace.resolve(), args.output.resolve())
            summary = {"drafts": str(args.output), "cases": len(result["cases"]),
                       "blocked": sum(bool(c["blockers"]) for c in result["cases"]), "runnable": False}
        elif args.action == "contracts":
            entries = []
            for file in args.drafts:
                library = read_json(file)
                for case in library["cases"]:
                    entries.append({"draft_file": str(file.resolve()), "draft_id": case["id"],
                        "split": "REVIEW", "covers": ["tools"], "verifiers": [],
                        "artifacts": case["suggested_artifacts"], "environment_acknowledgements": [],
                        "environment_review": "",
                        "note": "Choose independent acceptance and a separate-session holdout; no historical command is executable."})
            publish(args.output.resolve(), {"schema": "ruocun-replay-contracts-v1", "cases": entries})
            summary = {"contracts": str(args.output), "cases": len(entries), "runnable": False}
        else:
            template = read_json(args.template)
            suite = compile_cases(template, args.contracts.resolve())
            suite = validateRuntimeSuite(suite, Path(suite["repository"]))
            publish(args.output.resolve(), suite)
            summary = {"manifest": str(args.output), "cases": len(suite["cases"]), "model_requests_sent": 0}
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    except (OSError, ValueError, KeyError, TypeError):
        parser.exit(2, "回放材料未通过校验；检查原始归档、初始状态、来源版本及独立验收契约。未发起模型请求。\n")


if __name__ == "__main__":
    main()
