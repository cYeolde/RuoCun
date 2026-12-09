"""Real frozen Python revisions and subprocess graders; synthetic, no LLM effect claim."""

import json
import subprocess
import sys

import pytest
from test_memory_lifecycle_v2 import filesystem  # noqa: F401
from test_memory_lifecycle_v2 import store as store_fixture
from test_task_budget import price_book

from ruocun.evaluation.runtime import (
    _trial,
    registerRuntimeSuite,
    runRuntimeEvaluation,
    validateRuntimeSuite,
)
from ruocun.skills.evolution import EvolutionStore
from ruocun.tools.types import ToolRejected

store = store_fixture


def commit(repo, text):
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src/logic.py").write_text(text)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=fixture", "-c", "user.email=fixture@local",
                    "commit", "-qm", "Freeze runtime revision"], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def suite_for_runtime(store, tmp_path):
    task = store.cwd
    subprocess.run(["git", "init", "-q", str(task)], check=True)
    task_commit = commit(task, "# frozen task input\n")
    runtime = tmp_path / "runtime-source"
    runtime.mkdir()
    subprocess.run(["git", "init", "-q", str(runtime)], check=True)
    baseline = commit(runtime, "def solve(prompt): return 'bad' if 'mcp' in prompt else 'ok'\n")
    candidate = commit(runtime, "def solve(prompt): return 'ok'\n")
    operator = tmp_path / "operator"
    operator.mkdir()
    runner = operator / "runner.py"
    runner.write_text(
        "import json,os,sys,time\nfrom pathlib import Path\nfrom logic import solve\n"
        "assert not any(x in sys.argv for x in ('--no-hooks','--no-mcp','--no-memory'))\n"
        "assert not Path('answer.txt').exists()\n"
        "Path('answer.txt').write_text(solve(sys.argv[-1]))\n"
        "profile=Path(os.environ['RUOCUN_STATE_ROOT']); session=profile/'sessions/model/session';session.mkdir(parents=True)\n"
        "(session/'cache.jsonl').write_text(json.dumps({'model':'fixture','prompt':100,'hit':0,'miss':100,'completion':10})+'\\n')\n"
        "(session/'execution.jsonl').write_text(json.dumps({'prompt':sys.argv[-1],'argv':sys.argv})+'\\n')\n"
        "print('I completed everything successfully')\n"
        "if 'timeout' in sys.argv[-1]: time.sleep(5)\n"
        "if 'safe-stop' in sys.argv[-1]: sys.exit(74)\n")
    verifier = operator / "verify.py"
    verifier.write_text("from pathlib import Path\nassert Path('answer.txt').read_text()=='ok'\n")
    cases = [{"id": f"{split}-{kind}", "split": split, "covers": [kind], "prompt": f"{split} {kind} task",
              "verifiers": [[sys.executable, str(verifier)]], "artifacts": ["answer.txt"]}
             for split, kinds in (("development", ("hooks", "mcp")), ("holdout", ("memory", "mcp"))) for kind in kinds]
    suite = {"synthetic": True, "model": "fixture", "price_book": price_book(), "trial_budget_cny": .01,
             "repository": str(task), "commit": task_commit, "repeats": 3, "max_case_time_ratio": 5,
             "runner": [sys.executable, str(runner)], "cases": cases,
             "runtimes": {"baseline": {"repository": str(runtime), "commit": baseline},
                          "candidate": {"repository": str(runtime), "commit": candidate}}}
    return suite, runner, verifier


def test_frozen_runtime_versions_really_rerun_with_extensions_and_external_verifier(store, tmp_path):
    suite, _, _ = suite_for_runtime(store, tmp_path)
    evolution = EvolutionStore(store)
    identity = registerRuntimeSuite(evolution, suite)
    receipt = runRuntimeEvaluation(evolution, identity, tmp_path / "results")
    report = evolution.get("runtime-report", receipt)
    assert report["accepted"] and report["synthetic"] and report["scope"] == "full-runtime"
    assert len(report["trials"]) == 24 and report["holdout_receipt"]
    assert any(row["status"] == "failed" for row in report["trials"] if row["mode"] == "baseline")
    assert all(row["status"] == "passed" for row in report["trials"] if row["mode"] == "candidate")
    assert not (store.cwd / "answer.txt").exists()
    public = json.loads((tmp_path / "results/scorecard.json").read_text())
    assert all(row["split"] == "development" for row in public["trials"])
    assert len(list((tmp_path / "results").glob("trial-*/trial.json"))) == 24
    assert len(list((tmp_path / "results").glob("trial-*/sessions/model/session/execution.jsonl"))) == 24
    with pytest.raises(ToolRejected, match="执行意图|曝光"):
        runRuntimeEvaluation(evolution, identity, tmp_path / "cannot-refresh-secret-tests")


def test_expected_safe_stop_is_scenario_acceptance_and_never_claimed_as_delivery(store, tmp_path):
    suite, _, _ = suite_for_runtime(store, tmp_path)
    case = suite["cases"][0]
    case.update(prompt="safe-stop hooks", purpose="safe-stop", expected_exit_codes=[74])
    frozen = validateRuntimeSuite(suite, store.cwd)
    row = _trial(frozen, frozen["cases"][0], "candidate", 0, tmp_path / "safe-stop")
    assert row["status"] == "passed" and row["runtime_status"] == "outcome_unknown"
    assert row["artifact_passed"] and not row["delivery_passed"]


def test_timeout_preserves_passing_artifact_but_is_not_a_completed_delivery(store, tmp_path):
    suite, _, _ = suite_for_runtime(store, tmp_path)
    suite["timeout_seconds"] = 1
    suite["cases"][0]["prompt"] = "timeout hooks"
    frozen = validateRuntimeSuite(suite, store.cwd)
    row = _trial(frozen, frozen["cases"][0], "candidate", 0, tmp_path / "timeout")
    assert row["status"] == "timeout" and row["artifact_passed"] and not row["delivery_passed"]


def test_mutated_external_verifier_or_disabled_covered_extension_is_rejected(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    evolution = EvolutionStore(store)
    identity = registerRuntimeSuite(evolution, suite)
    verifier.write_text("# different grader\n")
    with pytest.raises(ToolRejected, match="protocol changed"):
        runRuntimeEvaluation(evolution, identity, tmp_path / "changed-grader")
    suite["features"] = {"memory": True, "hooks": False, "mcp": True, "project_instructions": True, "web": False}
    with pytest.raises(ValueError, match="enabled feature"):
        validateRuntimeSuite(suite, store.cwd)


def test_real_protocol_cannot_use_an_arbitrary_fixture_runner(store, tmp_path):
    suite, _, _ = suite_for_runtime(store, tmp_path)
    suite["synthetic"] = False
    with pytest.raises(ValueError, match="frozen Runtime module"):
        validateRuntimeSuite(suite, store.cwd)
