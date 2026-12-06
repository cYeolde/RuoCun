"""Synthetic runner tests validate the evaluator, not real-model task success."""

import json
import subprocess
import sys

import pytest

from ruocun.memory.evaluation import calibrate, evaluateMemory


@pytest.mark.parametrize("exit_code", [0, 74])
def test_fresh_trials_are_judged_by_external_verifier_and_unknown_usage_stays_unknown(tmp_path, exit_code):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "initial.txt").write_text("frozen input")
    subprocess.run(["git", "-C", str(repo), "add", "initial.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=fixture", "-c", "user.email=fixture@local",
                    "commit", "-qm", "frozen"], check=True)
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    runner = tmp_path / "runner.py"
    runner.write_text("import sys, pathlib\n"
                      "pathlib.Path('answer.txt').write_text('bad' if '--no-memory' in sys.argv else 'ok')\n"
                      "print('I successfully completed the task')\n"
                      f"sys.exit({exit_code} if '--no-memory' in sys.argv else 0)\n")
    verifier = tmp_path / "verifier.py"
    verifier.write_text("import pathlib, sys\nsys.exit(0 if pathlib.Path('answer.txt').read_text() == 'ok' else 1)\n")
    manifest = {"synthetic": True, "model": "synthetic-test-model", "runner": [sys.executable, str(runner)], "repeats": 2,
                "cases": [{"id": "fixture", "repository": "repo", "commit": commit,
                           "prompt": "Produce answer.txt", "artifacts": ["answer.txt"],
                           "verifiers": [[sys.executable, str(verifier)]]}]}
    output = tmp_path / "results"
    report = evaluateMemory(manifest, base=tmp_path, output=output)
    assert report["modes"]["off"]["passed"] == 0
    assert report["modes"]["on"]["passed"] == 2
    assert report["modes"]["off"]["status_counts"] == {"failed" if exit_code == 0 else "outcome_unknown": 2}
    assert all(trial["usage"]["prompt_tokens"] is None for trial in report["trials"])
    assert not (repo / "answer.txt").exists()
    assert report["human_agreement"] is None and report["synthetic"]
    assert len(list(output.glob("trial-*"))) == 4
    assert (output / "trial-0001" / "products" / "answer.txt").read_text() == "ok"
    assert json.loads((output / "scorecard.json").read_text())["cases"] == 1
    calibrated = calibrate(report, {"0": "failed", "1": "failed"})
    assert calibrated["labeled"] == (2 if exit_code == 0 else 1)
    assert calibrated["agreement"] == (.5 if exit_code == 0 else 0)
    assert calibrate(report, {})["agreement"] is None
