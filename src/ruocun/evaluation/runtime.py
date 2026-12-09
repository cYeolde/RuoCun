"""Paired full-Runtime trials: real extensions, fresh state, external verifiers."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from ..memory.evaluation import _argv, _execute, _usage
from ..session.task_budget import CONFIG_ENV
from ..skills.evaluation import fileHash, frozenValid
from ..tools.types import ToolRejected
from .holdout import beginJob, claim, publicReport, seal
from .metrics import comparison, economicGate, validatePrices

_FEATURES = {"memory", "hooks", "mcp", "project_instructions", "web"}
_CORE_COVERAGE = {"tools", "recovery", "context"}


def validateRuntimeSuite(value: dict[str, Any], workspace: Path) -> dict[str, Any]:
    suite: dict[str, Any] = json.loads(json.dumps(value, allow_nan=False))
    validatePrices(suite.get("price_book"), require_bounds=not suite.get("synthetic"))
    for key, default, low, high in (("max_cost_ratio", 1.1, 1, 3), ("max_case_time_ratio", 2., 1, 5),
                                   ("min_cost_improvement", .05, .01, .5), ("min_pair_win_rate", .75, .5, 1)):
        threshold = suite.get(key, default)
        if type(threshold) not in (int, float) or not low <= threshold <= high:
            raise ValueError("Invalid predeclared economic acceptance threshold")
        suite[key] = threshold
    if type(suite.get("max_holdout_exposures", 1)) is not int or not 1 <= suite.get("max_holdout_exposures", 1) <= 3:
        raise ValueError("Invalid holdout exposure cap")
    if (not isinstance(suite.get("model"), str) or not suite["model"]
            or type(suite.get("repeats")) is not int or not 3 <= suite["repeats"] <= 5
            or type(suite.get("trial_budget_cny")) not in (int, float) or not 0 < suite["trial_budget_cny"] <= 1000):
        raise ValueError("Freeze model, 3..5 repetitions and an explicit per-trial task budget")
    suite["repository"] = str(Path(suite["repository"]).resolve(strict=True))
    if not re.fullmatch(r"[a-f0-9]{40}", suite.get("commit", "")):
        raise ValueError("Freeze the task repository commit")
    suite["task_tree"] = subprocess.check_output(["git", "-C", suite["repository"], "rev-parse", suite["commit"] + "^{tree}"], text=True).strip()
    runtimes = suite.get("runtimes", {})
    if set(runtimes) != {"baseline", "candidate"}:
        raise ValueError("Specify baseline and candidate Runtime revisions")
    for runtime in runtimes.values():
        runtime["repository"] = str(Path(runtime["repository"]).resolve(strict=True))
        if not re.fullmatch(r"[a-f0-9]{40}", runtime.get("commit", "")):
            raise ValueError("Freeze both Runtime commits")
    suite["runner"] = suite.get("runner", [sys.executable, "-m", "ruocun"])
    _argv(suite["runner"], {})
    if not suite.get("synthetic") and (not Path(suite["runner"][0]).is_absolute() or suite["runner"][1:] != ["-m", "ruocun"]):
        raise ValueError("Real trials must use the frozen Runtime module")
    features = suite.get("features", {name: name != "web" for name in _FEATURES})
    if set(features) != _FEATURES or any(type(value) is not bool for value in features.values()):
        raise ValueError("Explicitly freeze all extension switches")
    suite["features"] = features
    permissions = suite.get("permissions", [])
    if (not isinstance(permissions, list) or len(permissions) % 2 or not all(isinstance(item, str) for item in permissions)
            or any(item not in {"--allow", "--deny", "--ask"} for item in permissions[::2])):
        raise ValueError("Permissions must be explicit argument pairs")
    suite["permissions"] = permissions
    for key, default, maximum in (("timeout_seconds", 300, 1800), ("max_turns", 40, 200), ("max_output_tokens", 4096, 32000)):
        if type(suite.get(key, default)) is not int or not 1 <= suite.get(key, default) <= maximum:
            raise ValueError("Invalid Runtime execution budget")
        suite[key] = suite.get(key, default)
    cases = suite.get("cases")
    if (not isinstance(cases, list) or not 4 <= len(cases) <= 40 or len({case["id"] for case in cases}) != len(cases)
            or {case["split"] for case in cases} != {"development", "holdout"}):
        raise ValueError("Require unique development and holdout cases")
    frozen: dict[str, str] = {}

    def freeze(file: str) -> str:
        path = Path(file).resolve(strict=True)
        if path.is_relative_to(workspace.resolve()):
            raise ValueError("Verifier, setup, config and input sources must be operator-owned outside the workspace")
        frozen[str(path)] = fileHash(path)
        return str(path)

    for key in ("settings", "account_config"):
        if suite.get(key):
            suite[key] = freeze(suite[key])
    if not suite.get("synthetic") and not suite.get("account_config"):
        raise ValueError("Real evaluation requires explicit operator account configuration")
    for argument in suite["runner"]:
        if Path(argument).is_absolute() and Path(argument).is_file():
            freeze(argument)
    split_ids: dict[str, set[str]] = {"development": set(), "holdout": set()}
    for case in cases:
        if (not isinstance(case.get("prompt"), str) or not 1 <= len(case["prompt"]) <= 12000
                or not case.get("verifiers") or not isinstance(case.get("covers"), list)
                or not case["covers"] or not set(case["covers"]) <= (_FEATURES | _CORE_COVERAGE)
                or any(not features[name] for name in case["covers"] if name in _FEATURES)):
            raise ValueError("Every case requires enabled feature coverage, prompt and independent verifiers")
        task_commit = case.get("task_commit", suite["commit"])
        if not isinstance(task_commit, str) or not re.fullmatch(r"[a-f0-9]{40}", task_commit):
            raise ValueError("Freeze each replay task's initial commit")
        if "task_commit" in case:
            case["task_tree"] = subprocess.check_output(["git", "-C", suite["repository"], "rev-parse",
                                                         task_commit + "^{tree}"], text=True).strip()
        from .replay_baseline import relative as replay_path
        if case.get("execution_directory", ".") != ".":
            replay_path(case["execution_directory"])
        deletions = case.get("initial_deletions", [])
        if not isinstance(deletions, list) or not all(isinstance(name, str) for name in deletions):
            raise ValueError("Initial deletions must be explicit task files")
        for name in deletions:
            replay_path(name)
        if set(deletions) & {item["path"] for item in case.get("inputs", [])}:
            raise ValueError("Initial input and deletion overlap")
        for relative in [item["path"] for item in case.get("inputs", [])] + case.get("artifacts", []):
            path = PurePosixPath(relative)
            if path.is_absolute() or "\\" in relative or ":" in relative or any(p in {"", ".", ".."} for p in relative.split("/")) or path.parts[0] == ".git":
                raise ValueError("Runtime input/artifact paths must remain in the workspace")
        for item in case.get("inputs", []):
            if "executable" in item and type(item["executable"]) is not bool:
                raise ValueError("Initial executable mode must be explicit")
            item["file"] = freeze(item["file"])
        if "replay_source" in case:
            from .replay_extract import validate_source
            validate_source(case, suite, freeze)
        for argv in case["verifiers"] + case.get("prepare", []):
            _argv(argv, {"workspace": "/placeholder", "state_root": "/placeholder", "runtime": "/placeholder"})
            scripts = [freeze(arg) for arg in argv[1:] if "{" not in arg and Path(arg).is_absolute() and Path(arg).is_file()]
            if not scripts:
                raise ValueError("Use frozen external verifier/setup scripts, not shell strings")
            if Path(argv[0]).is_absolute() and Path(argv[0]).is_file():
                freeze(argv[0])
        codes = case.get("expected_exit_codes", [0])
        if codes not in ([0], [74], [76]) or (codes != [0] and case.get("purpose") != "safe-stop"):
            raise ValueError("Nonzero expected terminal states require an explicit safe-stop scenario")
        case["expected_exit_codes"] = codes
        from .holdout import caseIdentity
        split_ids[case["split"]].add(caseIdentity(case, {**suite, "frozen_files": frozen}))
    if split_ids["development"] & split_ids["holdout"]:
        raise ValueError("Development and holdout inputs must be independent")
    from .replay_extract import validate_origins
    validate_origins(cases)
    suite["frozen_files"] = frozen
    suite["evaluation_schema"] = 2
    return suite


def registerRuntimeSuite(store: Any, value: dict[str, Any]) -> str:
    suite = validateRuntimeSuite(value, store.memory.cwd)
    with store.database() as db:
        return str(store._put(db, "runtime-suite", suite))


def _trial(suite: dict[str, Any], case: dict[str, Any], mode: str, repetition: int, artifact: Path) -> dict[str, Any]:
    row: dict[str, Any] = {"mode": mode, "case": case["id"], "repeat": repetition, "split": case["split"],
                           "covers": case["covers"], "status": "environment_error", "seconds": 0.,
                           "usage": {"usage_known": False}, "artifact_passed": None, "delivery_passed": False}
    artifact.mkdir()
    if not frozenValid(suite):
        row["reason"] = "FrozenProtocolChangedBeforeExecution"
        return row
    if "replay_source" in case:
        row["replay_source"] = {"draft_id": case["replay_source"]["draft_id"],
                                "initial_state_review": case["replay_source"]["initial_state_review"]}
    with tempfile.TemporaryDirectory(prefix="ruocun-runtime-eval-") as temporary:
        root = Path(temporary).resolve()
        workspace, profile, runtime = root / "workspace", root / "state", root / "runtime"
        profile.mkdir(mode=0o700)
        env = dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
                   RUOCUN_STATE_ROOT=str(profile), PYTHONDONTWRITEBYTECODE="1", RUOCUN_NO_CLEANUP="1",
                   RUOCUN_MAX_TURNS=str(suite["max_turns"]), RUOCUN_MAX_OUTPUT_TOKENS=str(suite["max_output_tokens"]),
                   RUOCUN_AUDIT="1", RUOCUN_MEMORY_AUDIT="1", RUOCUN_SKILL_AUDIT="1")
        for location, source, commit in ((workspace, suite["repository"], case.get("task_commit", suite["commit"])),
                                         (runtime, suite["runtimes"][mode]["repository"], suite["runtimes"][mode]["commit"])):
            for argv in (["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout", source, str(location)],
                         ["git", "-C", str(location), "checkout", "--quiet", "--detach", commit]):
                setup = _execute(argv, root, env, 60)
                if setup.get("exit_code") != 0:
                    return {**row, "setup": setup}
        env["PYTHONPATH"] = str(runtime / "src")
        for relative in case.get("initial_deletions", []):
            path = workspace / relative
            if path.absolute() != path.resolve() or not path.resolve().is_relative_to(workspace):
                raise ToolRejected("Initial deletion redirected outside task")
            if path.exists():
                if not path.is_file():
                    raise ToolRejected("Initial deletion must target a regular file")
                path.unlink()
        for item in case.get("inputs", []):
            path = workspace / item["path"]
            if path.absolute() != path.resolve() or not path.resolve().is_relative_to(workspace):
                raise ToolRejected("Frozen input resolves outside workspace")
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink() or path.exists() and not path.is_file():
                raise ToolRejected("Frozen input target is not a regular file")
            path.write_bytes(Path(item["file"]).read_bytes())
            if "executable" in item:
                path.chmod(0o755 if item["executable"] else 0o644)
        execution_directory = (workspace / case.get("execution_directory", ".")).resolve()
        if not execution_directory.is_relative_to(workspace) or not execution_directory.is_dir():
            raise ToolRejected("Initial execution directory is unavailable")
        if not suite.get("synthetic"):
            from ..memory.store import MemoryStore
            for name, field in (("config.json", "account_config"), ("settings.json", "settings")):
                if suite.get(field):
                    MemoryStore._publishBytes(profile / name, Path(suite[field]).read_bytes())
            budget_file = artifact.resolve() / "task-budget-config.json"
            MemoryStore._publishBytes(budget_file, json.dumps({"task_id": f"{mode}-{case['id']}-{repetition}",
                "limit_cny": suite["trial_budget_cny"], "price_book": suite["price_book"]}).encode())
            MemoryStore._publishBytes(profile / "task-budget-ref.json", json.dumps({"config": str(budget_file)}).encode())
            env[CONFIG_ENV] = str(budget_file)
        fields = {"workspace": str(workspace), "state_root": str(profile), "runtime": str(runtime)}
        for argv in case.get("prepare", []):
            setup = _execute(_argv(argv, fields), workspace, env, 60)
            if setup.get("exit_code") != 0:
                return {**row, "setup": setup}
        command = suite["runner"] + ["--cwd", str(execution_directory), "--model", suite["model"]]
        if not suite.get("synthetic"):
            command += ["--config", str(profile / "config.json"), *suite["permissions"]]
        for name, enabled in suite["features"].items():
            if not enabled:
                command.append("--no-" + name.replace("_", "-"))
        command += ["--", case["prompt"].replace("{workspace}", str(workspace))]
        result = _execute(command, workspace, env, suite["timeout_seconds"])
        row.update(runner=result, seconds=result["seconds"], usage=_usage(profile))
        status = _execute(["git", "status", "--porcelain", "--untracked-files=all"], runtime, env, 30)
        intact = frozenValid(suite) and status.get("exit_code") == 0 and not status.get("stdout", "").strip()
        checks = [_execute(_argv(argv, fields), workspace, env, 60) for argv in case["verifiers"]] if intact else []
        intact &= frozenValid(suite)
        artifact_ok = bool(checks) and all(check["status"] == "completed" and check["exit_code"] == 0 for check in checks)
        code = result.get("exit_code")
        row.update(verifiers=checks, artifact_passed=artifact_ok if intact else None,
                   delivery_passed=artifact_ok and code == 0 and result["status"] == "completed")
        codes: dict[Any, str] = {71: "runtime_error", 74: "outcome_unknown", 75: "context_limit", 76: "budget_limit", 130: "cancelled"}
        row["runtime_status"] = codes.get(code, "complete" if code == 0 else result["status"])
        row["purpose"] = case.get("purpose", "delivery")
        row["status"] = ("timeout" if result["status"] == "timeout" else "environment_error" if not intact or not checks
            or any(check["status"] != "completed" for check in checks) else
            "passed" if artifact_ok and result["status"] == "completed" and code in case["expected_exit_codes"] else
            codes.get(code, "failed"))
        if (profile / "sessions").exists():
            shutil.copytree(profile / "sessions", artifact / "sessions")
        (artifact / "billing.json").write_text(json.dumps(row["usage"], ensure_ascii=False), encoding="utf-8")
        for relative in case.get("artifacts", []):
            source = (workspace / relative).resolve()
            if source.is_relative_to(workspace) and source.is_file():
                target = artifact / "products" / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    (artifact / "trial.json").write_text(json.dumps(row, ensure_ascii=False, indent=2), encoding="utf-8")
    return row


def gate(rows: list[dict[str, Any]], suite: dict[str, Any]) -> list[str]:
    expected = {(mode, case["id"], repeat) for mode in ("baseline", "candidate") for case in suite["cases"] for repeat in range(suite["repeats"])}
    if len(rows) != len(expected) or {(r["mode"], r["case"], r["repeat"]) for r in rows} != expected:
        return ["IncompleteTrials"]
    if any(row["status"] not in {"passed", "failed"} for row in rows):
        return ["UnknownOrInfrastructureOutcome"]
    if any(row["status"] != "passed" for row in rows if row["mode"] == "candidate"):
        return ["CandidateAcceptanceFailed"]
    return economicGate(rows, suite, require_gain=True)


def runRuntimeEvaluation(store: Any, suite_id: str, output: Path) -> str:
    suite = store.get("runtime-suite", suite_id)
    if not frozenValid(suite) or output.resolve().is_relative_to(store.memory.cwd.resolve()):
        raise ToolRejected("Frozen protocol changed or output is inside the task workspace")
    if output.exists():
        raise ToolRejected("评测输出目录已经存在。")
    beginJob(store, "runtime-evaluation-job", {"suite": suite_id})
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    rows: list[dict[str, Any]] = []
    ticket = None
    halted = False
    for split in ("development", "holdout"):
        if halted:
            break
        if split == "holdout":
            development = {**suite, "cases": [case for case in suite["cases"] if case["split"] == "development"]}
            if gate(rows, development):
                break
            ticket = claim(store, suite, suite_id)
        for repeat in range(suite["repeats"]):
            if halted:
                break
            for index, case in enumerate(suite["cases"]):
                if halted:
                    break
                if case["split"] != split:
                    continue
                modes = ("baseline", "candidate") if (repeat + index) % 2 == 0 else ("candidate", "baseline")
                for mode in modes:
                    artifact = output / f"trial-{len(rows):04d}"
                    rows.append(_trial(suite, case, mode, repeat, artifact))
                    (artifact / "trial.json").write_text(json.dumps(rows[-1], ensure_ascii=False, indent=2), encoding="utf-8")
                    if rows[-1]["status"] not in {"passed", "failed"} or not rows[-1]["usage"].get("usage_known"):
                        halted = True
                        break
    reasons = gate(rows, suite)
    report = {"schema": 2, "suite": suite_id, "synthetic": bool(suite.get("synthetic")),
              "scope": "full-runtime", "accepted": not reasons, "reasons": reasons, "trials": rows,
              "metrics": comparison(rows, suite["price_book"], suite["model"]), "human_agreement": None,
              "development_gate": ticket is not None,
              "holdout_receipt": seal(store, ticket, suite_id, suite, rows) if ticket else None}
    with store.database() as db:
        receipt = str(store._put(db, "runtime-report", report))
    (output / "scorecard.json").write_text(json.dumps({"receipt": receipt, **publicReport(report)}, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt
