"""Independent skill trigger/outcome evaluation in fresh worktrees and state roots.

The operator registers the suite, runner and external verifier files before any
candidate is evaluated. This is process/workspace separation, not an OS sandbox.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from ..evaluation.holdout import beginJob, claim, publicReport, seal
from ..evaluation.metrics import comparison, economicGate, validatePrices
from ..memory.evaluation import _argv, _execute, _usage
from ..memory.learning import taskFingerprint
from ..tools.types import ToolRejected
from .package import bundleSnapshot, digest


def fileHash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validateSuite(value: dict[str, Any], workspace: Path) -> dict[str, Any]:
    suite: dict[str, Any] = json.loads(json.dumps(value))
    suite["evaluation_schema"] = suite.get("evaluation_schema", 1 if suite.get("synthetic") else 2)
    if suite["evaluation_schema"] == 2:
        validatePrices(suite.get("price_book"), require_bounds=not suite.get("synthetic"))
        if type(suite.get("repeats")) is not int or suite["repeats"] < 3:
            raise ValueError("Version 2 acceptance requires at least three paired repetitions")
        for key, default, low, high in (("max_cost_ratio", 1.1, 1, 3), ("max_case_time_ratio", 2., 1, 5),
                                       ("min_cost_improvement", .05, .01, .5), ("min_pair_win_rate", .75, .5, 1)):
            threshold = suite.get(key, default)
            if type(threshold) not in (int, float) or not low <= threshold <= high:
                raise ValueError("Invalid predeclared economic acceptance threshold")
            suite[key] = threshold
        if not suite.get("synthetic") and (type(suite.get("trial_budget_cny")) not in (int, float)
                                           or not 0 < suite["trial_budget_cny"] <= 1000):
            raise ValueError("Real version 2 trials need an explicit shared CNY budget")
        if type(suite.get("max_holdout_exposures", 1)) is not int or not 1 <= suite.get("max_holdout_exposures", 1) <= 3:
            raise ValueError("Holdout exposure limit must be 1..3")
    elif not suite.get("synthetic") or suite["evaluation_schema"] != 1:
        raise ValueError("Unpriced legacy evaluations are synthetic-only")
    cases = suite.get("cases", [])
    if (not isinstance(cases, list) or not 4 <= len(cases) <= 40
            or not isinstance(suite.get("model"), str) or not suite["model"].strip()
            or type(suite.get("repeats", 1)) is not int or not 1 <= suite.get("repeats", 1) <= 5):
        raise ValueError("Freeze a model, 4..40 cases and 1..5 repeats")
    if len({case["id"] for case in cases}) != len(cases):
        raise ValueError("Case IDs must be unique")
    if {case.get("split") for case in cases} != {"development", "holdout"}:
        raise ValueError("Both development and independent holdout cases are required")
    for split in ("development", "holdout"):
        if {case.get("expected_skill") for case in cases if case["split"] == split} != {True, False}:
            raise ValueError("Each split requires trigger-positive and trigger-negative cases")
    for key, default, maximum in (("max_turns", 40, 200), ("max_output_tokens", 4096, 32000), ("timeout_seconds", 300, 1800)):
        if type(suite.get(key, default)) is not int or not 1 <= suite.get(key, default) <= maximum:
            raise ValueError("Invalid execution budget")
        suite[key] = suite.get(key, default)
    for key, ratio_default in (("max_token_ratio", 1.25), ("max_time_ratio", 2.0)):
        if not isinstance(suite.get(key, ratio_default), (int, float)) or not 1 <= suite.get(key, ratio_default) <= 10:
            raise ValueError("Invalid regression threshold")
        suite[key] = suite.get(key, ratio_default)
    source = Path(suite["repository"]).resolve(strict=True)
    suite["repository"] = str(source)
    commit = suite.get("commit", "")
    if len(commit) != 40 or any(char not in "0123456789abcdef" for char in commit):
        raise ValueError("Freeze a full repository commit")
    if suite["evaluation_schema"] == 2:
        suite["task_tree"] = subprocess.check_output(["git", "-C", str(source), "rev-parse", commit + "^{tree}"], text=True).strip()
    runner = suite.get("runner", [sys.executable, "-m", "ruocun"])
    _argv(runner, {})
    if not suite.get("synthetic"):
        runtime = Path(suite["runtime_repository"]).resolve(strict=True)
        runtime_commit = suite.get("runtime_commit", "")
        if len(runtime_commit) != 40 or any(char not in "0123456789abcdef" for char in runtime_commit):
            raise ValueError("Freeze the Runtime repository and commit")
        suite["runtime_repository"] = str(runtime)
        if runner != [runner[0], "-m", "ruocun"] or not Path(runner[0]).is_absolute():
            raise ValueError("Real evaluation uses the frozen Runtime module, not an arbitrary runner")
        account = Path(suite["account_config"]).resolve(strict=True)
        if account.is_relative_to(workspace.resolve()):
            raise ValueError("Account config must be operator-owned and outside the workspace")
        suite["account_config"] = str(account)
    suite["runner"] = runner
    frozen: dict[str, str] = {}
    split_inputs: dict[str, set[str]] = {"development": set(), "holdout": set()}
    for field in ("account_config", "settings"):
        if suite.get(field):
            external = Path(suite[field]).resolve(strict=True)
            if external.is_relative_to(workspace.resolve()):
                raise ValueError("Operator config must be outside the task workspace")
            suite[field] = str(external)
            frozen[str(external)] = fileHash(external)
    permission_args = suite.get("permissions", [])
    if (not isinstance(permission_args, list) or len(permission_args) % 2
            or any(permission_args[index] not in {"--allow", "--deny", "--ask"} for index in range(0, len(permission_args), 2))
            or not all(isinstance(item, str) for item in permission_args)):
        raise ValueError("Permissions must be explicit --allow/--deny/--ask argument pairs")
    suite["permissions"] = permission_args
    for case in cases:
        if (not isinstance(case.get("prompt"), str) or not 1 <= len(case["prompt"]) <= 12000
                or type(case.get("expected_skill")) is not bool or not case.get("verifiers")):
            raise ValueError("Every case needs a prompt, trigger expectation and external verifier")
        inputs = []
        for item in case.get("inputs", []):
            relative = item["path"]
            relative_path = PurePosixPath(relative)
            if (relative_path.is_absolute() or not relative_path.parts or "\\" in relative or ":" in relative
                    or any(part in {"", ".", ".."} for part in relative.split("/"))
                    or relative_path.parts[0] in {".git", ".ruocun"}):
                raise ValueError("Case input destinations must stay inside the workspace")
            file = Path(item["file"]).resolve(strict=True)
            if file.is_relative_to(workspace.resolve()) or ".versions" in file.parts:
                raise ValueError("Frozen case inputs must be operator-owned")
            frozen[str(file)] = fileHash(file)
            item["file"] = str(file)
            inputs.append((relative, frozen[str(file)]))
        split_inputs[case["split"]].add(digest({"prompt": taskFingerprint(case["prompt"]), "inputs": sorted(inputs)}))
        for command in case["verifiers"]:
            _argv(command, {"workspace": "/placeholder", "state_root": "/placeholder"})
            external_script = False
            for argument in command:
                if "{" in argument:
                    continue
                path = Path(argument)
                if path.is_absolute() and path.is_file():
                    physical = path.resolve(strict=True)
                    if physical.is_relative_to(workspace.resolve()) or ".versions" in physical.parts:
                        raise ValueError("Acceptance files must be outside the task workspace and candidate bundles")
                    frozen[str(physical)] = fileHash(physical)
                    external_script |= argument != command[0]
            if not external_script:
                raise ValueError("An external verifier file is required, not a shell string or in-workspace test")
    for argument in runner:
        path = Path(argument)
        if path.is_absolute() and path.is_file():
            frozen[str(path.resolve())] = fileHash(path.resolve())
    if split_inputs["development"] & split_inputs["holdout"]:
        raise ValueError("Development and holdout cannot reuse identical normalized prompts and input versions")
    suite["frozen_files"] = frozen
    return suite


def frozenValid(suite: dict[str, Any]) -> bool:
    try:
        return all(fileHash(Path(path)) == expected for path, expected in suite["frozen_files"].items())
    except OSError:
        return False


def acceptance(trials: list[dict[str, Any]], suite: dict[str, Any], *, hasBaseline: bool) -> tuple[bool, list[str]]:
    reasons = []
    groups = {mode: [trial for trial in trials if trial["mode"] == mode] for mode in ("off", "baseline", "candidate")}
    expected = len(suite["cases"]) * suite.get("repeats", 1)
    if any(len(rows) != expected for rows in groups.values()):
        reasons.append("IncompleteTrials")
    identities = {(case["id"], repetition) for case in suite["cases"] for repetition in range(suite.get("repeats", 1))}
    if any({(row["case"], row["repeat"]) for row in rows} != identities for rows in groups.values()):
        reasons.append("WrongTrialIdentity")
    if any(row["status"] not in {"passed", "failed"} for rows in groups.values() for row in rows):
        reasons.append("UnknownOrEnvironmentOutcome")
    if any(row["status"] != "passed" for row in groups["candidate"]):
        reasons.append("CandidateAcceptanceFailed")
    baseline = {(row["case"], row["repeat"]): row for row in groups["baseline"]}
    if any(baseline.get((row["case"], row["repeat"]), {}).get("status") == "passed" and row["status"] != "passed"
           for row in groups["candidate"]):
        reasons.append("OutcomeRegression")
    # Unknown usage is visible and blocks cost-based publication rather than becoming zero.
    if any(not row.get("usage", {}).get("usage_known") for rows in groups.values() for row in rows):
        reasons.append("UnknownUsage")
    if suite.get("evaluation_schema") == 2:
        if not reasons:
            reasons += economicGate(trials, suite, require_gain=hasBaseline)
        return not reasons, reasons
    if not reasons:
        def tokens(rows: list[dict[str, Any]]) -> int:
            return sum(row["usage"]["prompt_tokens"] + row["usage"]["completion_tokens"] for row in rows)
        old, new = groups["baseline"], groups["candidate"]
        if tokens(new) > max(1, tokens(old)) * suite["max_token_ratio"]:
            reasons.append("TokenRegression")
        if sum(row["seconds"] for row in new) > max(.01, sum(row["seconds"] for row in old)) * suite["max_time_ratio"]:
            reasons.append("LatencyRegression")
        gain = (sum(row["status"] == "passed" for row in new) > sum(row["status"] == "passed" for row in old)
                or tokens(new) < tokens(old))
        if hasBaseline and not gain:
            reasons.append("NoMeasuredGain")
    return not reasons, reasons


def runEvaluation(evolution: Any, candidateId: str, suiteId: str, output: Path) -> str:
    candidate, suite = evolution.get("candidate", candidateId), evolution.get("suite", suiteId)
    if not frozenValid(suite):
        raise ToolRejected("注册后的验收文件已变化，须由维护者重新注册。")
    packages = {"candidate": evolution.packageFiles(candidate["version"]),
                "baseline": evolution.packageFiles(candidate["base"]) if candidate["base"] else None, "off": None}
    if suite.get("evaluation_schema") == 2:
        if output.exists() or output.resolve().is_relative_to(evolution.memory.cwd.resolve()):
            raise ToolRejected("需要工作区外的全新评测输出目录。")
        beginJob(evolution, "skill-evaluation-job", {"candidate": candidateId, "suite": suiteId})
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    trials: list[dict[str, Any]] = []
    schema2 = suite.get("evaluation_schema") == 2
    if schema2 and output.resolve().is_relative_to(evolution.memory.cwd.resolve()):
        raise ToolRejected("评测结果和留出证据必须保存在任务工作区外。")
    ticket = None
    halted = False
    schedule = [(repeat, index, case) for repeat in range(suite.get("repeats", 1))
                for index, case in enumerate(suite["cases"])]
    if schema2:
        schedule.sort(key=lambda row: (row[2]["split"] == "holdout", row[0], row[1]))
    for repetition, index, case in schedule:
        if halted:
            break
        if schema2 and case["split"] == "holdout" and ticket is None:
            development = {**suite, "cases": [item for item in suite["cases"] if item["split"] == "development"]}
            if not acceptance(trials, development, hasBaseline=bool(candidate["base"]))[0]:
                break  # No holdout access or exposure unless the development gate passes.
            ticket = claim(evolution, suite, candidateId)
        modes = ["off", "baseline", "candidate"]
        offset = (index + repetition) % 3
        for mode in modes[offset:] + modes[:offset]:
            artifact = output / f"trial-{len(trials):04d}"
            artifact.mkdir()
            trial: dict[str, Any] = {"mode": mode, "case": case["id"], "split": case["split"],
                "repeat": repetition, "status": "environment_error", "usage": {"usage_known": False}, "seconds": 0.0}
            with tempfile.TemporaryDirectory(prefix="ruocun-skill-eval-") as temporary:
                root = Path(temporary).resolve()
                workspace, profile = root / "workspace", root / "state"
                profile.mkdir()
                env = dict(os.environ, RUOCUN_STATE_ROOT=str(profile), RUOCUN_NO_CLEANUP="1",
                           PYTHONDONTWRITEBYTECODE="1",
                           RUOCUN_SKILL_EVAL_ONLY=candidate["name"], RUOCUN_SKILL_AUDIT="1",
                           RUOCUN_MAX_TURNS=str(suite["max_turns"]), RUOCUN_MAX_OUTPUT_TOKENS=str(suite["max_output_tokens"]))
                setup = _execute(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout",
                                  suite["repository"], str(workspace)], root, env, 60)
                if setup.get("exit_code") == 0:
                    setup = _execute(["git", "checkout", "--quiet", "--detach", suite["commit"]], workspace, env, 60)
                runtime = root / "runtime"
                if setup.get("exit_code") == 0 and not suite.get("synthetic"):
                    setup = _execute(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout",
                                      suite["runtime_repository"], str(runtime)], root, env, 60)
                    if setup.get("exit_code") == 0:
                        setup = _execute(["git", "checkout", "--quiet", "--detach", suite["runtime_commit"]], runtime, env, 60)
                    env["PYTHONPATH"] = str(runtime / "src")
                if setup.get("exit_code") != 0:
                    trial["setup"] = setup
                else:
                    for item in case.get("inputs", []):
                        destination = (workspace / item["path"]).resolve()
                        if not destination.is_relative_to(workspace):
                            raise ToolRejected("回放输入路径越界。")
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.write_bytes(Path(item["file"]).read_bytes())
                    package = packages[mode]
                    if package:
                        for relative, text in package.items():
                            path = workspace / ".ruocun" / "skills" / candidate["name"] / relative
                            path.parent.mkdir(parents=True, exist_ok=True)
                            path.write_bytes(text.encode("utf-8"))  # Preserve the accepted content version on Windows too.
                    fields = {"workspace": str(workspace), "state_root": str(profile)}
                    command = _argv(suite["runner"], fields) + ["--cwd", str(workspace), "--model", suite["model"], "--no-memory"]
                    if not suite.get("synthetic"):
                        from ..memory.store import MemoryStore
                        MemoryStore._publishBytes(profile / "config.json", Path(suite["account_config"]).read_bytes())
                        command += ["--config", str(profile / "config.json"), "--no-hooks", "--no-mcp",
                                    "--no-project-instructions", "--no-web", *suite["permissions"]]
                        if suite.get("settings"):
                            MemoryStore._publishBytes(profile / "settings.json", Path(suite["settings"]).read_bytes())
                    if not package:
                        command.append("--no-skills")
                    command += ["--", case["prompt"]]
                    if schema2 and not suite.get("synthetic"):
                        from ..session.task_budget import CONFIG_ENV
                        budget = {"task_id": f"{candidateId}-{len(trials)}", "limit_cny": suite["trial_budget_cny"],
                                  "price_book": suite["price_book"]}
                        budget_file = artifact.resolve() / "task-budget-config.json"
                        MemoryStore._publishBytes(budget_file, json.dumps(budget).encode())
                        MemoryStore._publishBytes(profile / "task-budget-ref.json", json.dumps({"config": str(budget_file)}).encode())
                        env[CONFIG_ENV] = str(budget_file)
                    result = _execute(command, workspace, env, suite["timeout_seconds"])
                    trial.update(runner=result, usage=_usage(profile), seconds=result.get("seconds", 0.0))
                    intact = frozenValid(suite)
                    if package:
                        version = candidate["version"] if mode == "candidate" else candidate["base"]
                        try:
                            seeded = workspace / ".ruocun" / "skills" / candidate["name"] / "SKILL.md"
                            intact &= bundleSnapshot(seeded) == evolution.get("package", version)["hashes"]
                        except (OSError, ValueError, ToolRejected):
                            intact = False
                    # Also catch changed candidate resources, not just grader changes.
                    for version in {candidate["version"], candidate["base"]} - {None}:
                        try:
                            evolution.packageFiles(version)
                        except (OSError, ValueError, ToolRejected):
                            intact = False
                    if runtime.exists():
                        status = _execute(["git", "status", "--porcelain", "--untracked-files=all"], runtime, env, 30)
                        intact &= status.get("exit_code") == 0 and not status.get("stdout", "").strip()
                    checks = ([_execute(_argv(argv, fields), workspace, env, 60) for argv in case["verifiers"]]
                              if intact else [{"status": "environment_error", "exit_code": None, "error": "FrozenInputsChanged"}])
                    intact &= frozenValid(suite)
                    loaded: list[dict[str, Any]] = []
                    for trace in profile.glob("sessions/*/skill-trace.jsonl"):
                        loaded.extend(json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line.strip())
                    # Some session layouts have one more model/account level.
                    for trace in profile.glob("sessions/*/*/skill-trace.jsonl"):
                        loaded.extend(json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines() if line.strip())
                    invoked = any(event.get("kind") == "loaded" and event.get("name") == candidate["name"] for event in loaded)
                    expected_version = candidate["version"] if mode == "candidate" else candidate["base"]
                    version_ok = all(event.get("version") == expected_version for event in loaded
                                     if event.get("kind") == "loaded" and event.get("name") == candidate["name"])
                    trigger_ok = invoked == (case["expected_skill"] if package else False) and version_ok
                    trial.update(verifiers=checks, skill_trace=loaded, trigger_ok=trigger_ok)
                    code = result.get("exit_code")
                    trial["status"] = ("timeout" if result["status"] == "timeout" else
                        "environment_error" if result["status"] != "completed" or not intact
                        or any(check["status"] != "completed" for check in checks)
                            or code not in {0, 71, 74, 75, 76, 130} else
                            {71: "runtime_error", 74: "outcome_unknown", 75: "context_limit", 76: "budget_limit", 130: "cancelled"}[code]
                            if code in {71, 74, 75, 76, 130} else
                        "passed" if code == 0 and trigger_ok and all(check["exit_code"] == 0 for check in checks) else "failed")
                    if (profile / "sessions").exists():
                        shutil.copytree(profile / "sessions", artifact / "sessions")
                    for relative in case.get("artifacts", []):
                        product = (workspace / relative).resolve()
                        if product.is_relative_to(workspace) and product.is_file():
                            target = artifact / "products" / relative
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(product, target)
            trials.append(trial)
            (artifact / "trial.json").write_text(json.dumps(trial, ensure_ascii=False, indent=2), encoding="utf-8")
            if schema2 and (trial["status"] not in {"passed", "failed"} or not trial["usage"].get("usage_known")):
                halted = True
                break
    accepted, reasons = acceptance(trials, suite, hasBaseline=bool(candidate["base"]))
    report = {"schema": suite.get("evaluation_schema", 1), "project": evolution.memory.projectId, "candidate": candidateId, "suite": suiteId,
              "synthetic": bool(suite.get("synthetic")), "accepted": accepted, "reasons": reasons,
              "trials": trials, "model": suite["model"], "commit": suite["commit"],
              "runtime_commit": suite.get("runtime_commit"), "suite_digest": digest(suite), "human_agreement": None}
    if schema2:
        report["metrics"] = comparison(trials, suite["price_book"], suite["model"])
        report["holdout_receipt"] = seal(evolution, ticket, candidateId, suite, trials) if ticket else None
        report["development_gate"] = ticket is not None
    receipt = str(evolution.issueReport(report))
    (output / "scorecard.json").write_text(json.dumps({"receipt": receipt, **(publicReport(report) if schema2 else report)}, ensure_ascii=False, indent=2), encoding="utf-8")
    return receipt
