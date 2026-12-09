"""Run paired memory off/on trials in fresh checkouts with external verifiers.

No model is called by importing this module. Running a manifest explicitly
executes its configured runner and verifier commands (argv only, never a shell).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from .frontmatter import parseMemoryFile, serializeMemory
from .identity import projectId
from .secrets import redactSecrets


def _execute(argv: Sequence[str], cwd: Path, env: dict[str, str], timeout: int) -> dict[str, Any]:
    started = time.monotonic()
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen(list(argv), cwd=cwd, env=env, stdout=stdout, stderr=stderr,
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0)
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                else:
                    try:
                        getattr(os, "killpg")(process.pid, getattr(signal, "SIGKILL"))
                    except ProcessLookupError:
                        pass
                process.wait(timeout=10)
                return {"status": "timeout", "exit_code": None, "seconds": time.monotonic() - started}
            def tail(stream: Any, limit: int) -> str:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - limit))
                return redactSecrets(stream.read().decode("utf-8", errors="replace"))
            return {"status": "completed", "exit_code": process.returncode,
                    "seconds": time.monotonic() - started,
                    "stdout": tail(stdout, 16000), "stderr": tail(stderr, 8000),
                    "stdout_truncated": stdout.seek(0, 2) > 16000,
                    "stderr_truncated": stderr.seek(0, 2) > 8000}
    except OSError as exc:
        return {"status": "environment_error", "exit_code": None,
                "error": type(exc).__name__, "seconds": time.monotonic() - started}


def _argv(values: Any, fields: dict[str, str]) -> list[str]:
    if not isinstance(values, list) or not values or not all(isinstance(value, str) for value in values):
        raise ValueError("Commands must be non-empty argv arrays")
    return [value.format_map(fields) for value in values]


def _usage(profile: Path) -> dict[str, Any]:
    budget_file = profile / "task-budget-config.json"
    reference = profile / "task-budget-ref.json"
    if reference.exists():
        budget_file = Path(json.loads(reference.read_text("utf-8"))["config"])
    if budget_file.exists():
        from ..session.task_budget import TaskBudget
        task_budget = TaskBudget(budget_file)
        ledger = task_budget.status()
        rows = ledger["requests"]
        known = bool(rows) and all(row["status"] in {"settled", "rejected"} for row in rows)
        buckets: dict[str, Any] = {}
        for row in rows:
            if row["usage"] == "null":
                continue  # An explicitly contracted unbilled attempt still appears in the ledger.
            value = json.loads(row["usage"])
            if not isinstance(value, dict):
                continue
            bucket = buckets.setdefault(row["model"], {"prompt_tokens": 0, "completion_tokens": 0,
                                                       "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 0})
            for key in bucket:
                if type(value.get(key)) is not int:
                    known = False
                else:
                    bucket[key] += value[key]
        return {"usage_known": known, "models": buckets, "usage_records": len(rows),
                "prompt_tokens": sum(row["prompt_tokens"] for row in buckets.values()) if known else None,
                "completion_tokens": sum(row["completion_tokens"] for row in buckets.values()) if known else None,
                "billing_requests": rows, "billing_price_version": ledger["price_version"],
                "billing_cost_micro_cny": ledger["settled_micro_cny"] if known else None,
                "billing_price_digest": hashlib.sha256(json.dumps(task_budget.config["price_book"], sort_keys=True).encode()).hexdigest()}
    rows = []
    for file in profile.glob("sessions/*/*/cache.jsonl"):
        for line in file.read_text(encoding="utf-8").splitlines():
            rows.append(json.loads(line))
    known = bool(rows) and all(type(row.get("prompt")) is int and type(row.get("completion")) is int for row in rows)
    buckets = {}
    if rows and all(isinstance(row.get("model"), str) for row in rows):
        for row in rows:
            bucket = buckets.setdefault(row["model"], {"prompt_tokens": 0, "completion_tokens": 0,
                                                       "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": 0})
            for target, key in (("prompt_tokens", "prompt"), ("completion_tokens", "completion"),
                                ("prompt_cache_hit_tokens", "hit"), ("prompt_cache_miss_tokens", "miss")):
                if type(row.get(key)) is not int or bucket[target] is None:
                    bucket[target] = None
                else:
                    bucket[target] += row[key]
    return {"prompt_tokens": sum(row["prompt"] for row in rows) if known else None,
            "completion_tokens": sum(row["completion"] for row in rows) if known else None,
            "usage_records": len(rows), "usage_known": known, **({"models": buckets} if buckets else {})}


def evaluateMemory(manifest: dict[str, Any], *, base: Path, output: Path) -> dict[str, Any]:
    cases = manifest.get("cases")
    repeats = manifest.get("repeats", 1)
    if not isinstance(cases, list) or not cases or type(repeats) is not int or not 1 <= repeats <= 20:
        raise ValueError("A non-empty case set and 1..20 repeats are required")
    model = manifest.get("model")
    maximum = manifest.get("max_turns", 40)
    output_limit = manifest.get("max_output_tokens", 4096)
    if not isinstance(model, str) or not model.strip() or type(maximum) is not int or not 1 <= maximum <= 1000:
        raise ValueError("Freeze a model and a 1..1000 turn budget")
    if type(output_limit) is not int or not 1 <= output_limit <= 128000:
        raise ValueError("Invalid output-token budget")
    output.mkdir(parents=True, exist_ok=False)
    trials: list[dict[str, Any]] = []
    case_ids = [case.get("id") for case in cases if isinstance(case, dict)]
    if len(case_ids) != len(cases) or len(set(case_ids)) != len(case_ids):
        raise ValueError("Case IDs must be unique")
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str):
            raise ValueError("Every case requires an id")
        source = (base / case["repository"]).resolve()
        commit = case.get("commit")
        if not source.is_dir() or not isinstance(commit, str) or len(commit) != 40 or any(
                char not in "0123456789abcdef" for char in commit):
            raise ValueError("Freeze each source repository to a full commit SHA")
        for repetition in range(repeats):
            # Alternate the pair order to reduce fixed-order bias.
            for enabled in ((False, True) if repetition % 2 == 0 else (True, False)):
                index = len(trials)
                artifact = output / f"trial-{index:04d}"
                artifact.mkdir()
                trial: dict[str, Any] = {"trial_id": index, "case": case["id"], "repeat": repetition,
                    "memory": enabled, "commit": commit, "status": "environment_error"}
                if trace := case.get("source_trace"):
                    trace_file = (base / trace).resolve()
                    with trace_file.open("rb") as stream:
                        trial["source_trace_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
                with tempfile.TemporaryDirectory(prefix="ruocun-memory-eval-") as temporary:
                    root = Path(temporary).resolve()
                    workspace, profile = root / "workspace", root / "state"
                    profile.mkdir()
                    env = dict(os.environ, RUOCUN_STATE_ROOT=str(profile), RUOCUN_NO_CLEANUP="1",
                               RUOCUN_MAX_TURNS=str(maximum), RUOCUN_MAX_OUTPUT_TOKENS=str(output_limit))
                    cloned = _execute(["git", "clone", "--quiet", "--no-hardlinks", "--no-checkout",
                                       str(source), str(workspace)], root, env, 60)
                    checked = (_execute(["git", "checkout", "--quiet", "--detach", commit], workspace, env, 60)
                               if cloned.get("exit_code") == 0 else cloned)
                    if checked.get("exit_code") != 0:
                        trial["setup"] = checked
                    else:
                        for seed in case.get("memories", []) if enabled else []:
                            raw = (base / seed["file"]).read_text(encoding="utf-8")
                            memory = parseMemoryFile(Path(seed["file"]).stem, raw)
                            scope = seed["scope"]
                            if memory is None or scope not in {"project", "user", "knowledge"}:
                                raise ValueError("Invalid frozen memory seed")
                            directory = (workspace / ".ruocun" / "memory" if scope == "project" else
                                         profile / ("knowledge" if scope == "knowledge" else "memory"))
                            directory.mkdir(parents=True, exist_ok=True)
                            target = directory / f"seed-{len(list(directory.glob('*.md')))}.md"
                            memory = replace(memory, name=target.stem,
                                             origin=projectId(workspace) if scope != "user" else None)
                            target.write_text(serializeMemory(memory), encoding="utf-8")
                        fields = {"workspace": str(workspace), "state_root": str(profile),
                                  "case_dir": str(base.resolve())}
                        verifiers = case.get("verifiers", [])
                        if not verifiers:
                            raise ValueError("Every task needs an external final-state verifier")
                        verifier_commands = [_argv(argv, fields) for argv in verifiers]
                        frozen_files: dict[str, str] = {}
                        for argv in verifier_commands:
                            for argument in argv:
                                path = Path(argument)
                                if path.is_absolute() and path.is_file() and not path.is_relative_to(workspace):
                                    with path.open("rb") as stream:
                                        frozen_files[str(path)] = hashlib.file_digest(stream, "sha256").hexdigest()
                        trial["verifier_files_sha256"] = frozen_files
                        command = _argv(manifest["runner"], fields)
                        if "--model" in command:
                            raise ValueError("Set model in the manifest, not in runner")
                        command += ["--cwd", str(workspace), "--model", model]
                        command += ["--memory-strategy", "task"] if enabled else ["--no-memory"]
                        command += ["--", case["prompt"]]
                        result = _execute(command, workspace, env, case.get("timeout_seconds", 300))
                        (artifact / "runner.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
                        trial.update(runner=result, usage=_usage(profile))
                        changed = []
                        for file, digest in frozen_files.items():
                            try:
                                with Path(file).open("rb") as stream:
                                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                                        changed.append(file)
                            except OSError:
                                changed.append(file)
                        checks = ([{"status": "environment_error", "exit_code": None,
                                   "error": "FrozenVerifierChanged"}] if changed else
                                  [_execute(argv, workspace, env, 60) for argv in verifier_commands])
                        trial["verifiers"] = checks
                        trial["status"] = ("timeout" if result["status"] == "timeout" else
                            "environment_error" if result["status"] == "environment_error"
                            or any(check["status"] != "completed" for check in checks) else
                            {71: "runtime_error", 74: "outcome_unknown", 75: "context_limit", 130: "cancelled"}[result["exit_code"]]
                            if result["exit_code"] in {71, 74, 75, 130} else
                            "passed" if result["exit_code"] == 0 and all(check["exit_code"] == 0 for check in checks)
                            else "failed")
                        # Preserve the fresh runtime evidence, never inject old receipts.
                        if (profile / "sessions").exists():
                            shutil.copytree(profile / "sessions", artifact / "sessions")
                        diff = _execute(["git", "diff", "--binary", commit, "--"], workspace, env, 30)
                        (artifact / "diff.json").write_text(json.dumps(diff, ensure_ascii=False, indent=2))
                        for relative in case.get("artifacts", []):
                            path = (workspace / relative).resolve()
                            if not path.is_relative_to(workspace) or not path.is_file():
                                continue
                            target = artifact / "products" / path.relative_to(workspace)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(path, target)
                trials.append(trial)
                (artifact / "trial.json").write_text(json.dumps(trial, ensure_ascii=False, indent=2))
    modes = {}
    for enabled in (False, True):
        selected = [trial for trial in trials if trial["memory"] is enabled]
        passed = sum(trial["status"] == "passed" for trial in selected)
        valid = [trial for trial in selected if trial["status"] in {"passed", "failed"}]
        modes["on" if enabled else "off"] = {"started": len(selected), "valid": len(valid), "passed": passed,
            "pass_rate_all_started": passed / len(selected),
            "pass_rate_valid": passed / len(valid) if valid else None,
            "environment_errors": sum(trial["status"] == "environment_error" for trial in selected),
            "timeouts": sum(trial["status"] == "timeout" for trial in selected),
            "status_counts": dict(Counter(trial["status"] for trial in selected))}
    report = {"schema": 1, "synthetic": manifest.get("synthetic", False), "model": model,
              "max_turns": maximum, "max_output_tokens": output_limit,
              "runner_sha256": hashlib.sha256(json.dumps(manifest["runner"]).encode()).hexdigest(),
              "manifest_sha256": hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(),
              "cases": len(cases), "repeats": repeats, "modes": modes, "trials": trials,
              "human_agreement": None, "note": "Outcome determined by configured verifiers; no fabricated human labels."}
    (output / "scorecard.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def calibrate(report: dict[str, Any], labels: dict[str, str]) -> dict[str, Any]:
    """Independent human labels keyed by trial_id; missing labels remain unknown."""
    pairs = [(trial["status"], labels.get(str(trial["trial_id"]))) for trial in report["trials"]
             if trial["status"] in {"passed", "failed"}]
    labeled = [(actual, label) for actual, label in pairs if label in {"passed", "failed"}]
    agreement = sum(actual == label for actual, label in labeled)
    return {"labeled": len(labeled), "eligible": len(pairs), "agree": agreement,
            "agreement": agreement / len(labeled) if labeled else None,
            "coverage": len(labeled) / len(pairs) if pairs else None,
            "human_passed": sum(label == "passed" for _, label in labeled),
            "human_failed": sum(label == "failed" for _, label in labeled)}

