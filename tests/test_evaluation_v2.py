"""Price-aware gates and bounded holdout access. No paid model calls."""

import asyncio
import copy
import json

import pytest
from test_memory_lifecycle_v2 import filesystem  # noqa: F401
from test_memory_lifecycle_v2 import store as store_fixture
from test_skill_evolution import learned, suite_for
from test_task_budget import price_book

from ruocun.evaluation.holdout import claim
from ruocun.evaluation.metrics import comparison, economicGate, tokenCost
from ruocun.skills.evaluation import runEvaluation
from ruocun.tools.types import ToolRejected

store = store_fixture


def paired_trials():
    suite = {"model": "fixture", "price_book": price_book(), "min_cost_improvement": .05,
             "min_pair_win_rate": .75, "max_cost_ratio": 1.1, "max_case_time_ratio": 2.0}
    rows = []
    for case in ("a", "b", "c", "d"):
        for repeat in range(3):
            for mode in ("baseline", "candidate"):
                newer = mode == "candidate"
                rows.append({"mode": mode, "case": case, "repeat": repeat, "status": "passed", "seconds": 1.,
                             "usage": {"usage_known": True, "prompt_tokens": 200 if newer else 100,
                                       "prompt_cache_hit_tokens": 200 if newer else 0,
                                       "completion_tokens": 1 if newer else 20}})
    return suite, rows


def test_more_tokens_can_be_cheaper_and_gate_uses_pinned_price_version():
    suite, rows = paired_trials()
    assert not economicGate(rows, suite, require_gain=True)
    report = comparison(rows, suite["price_book"], "fixture")
    assert report["modes"]["candidate"]["cost_micro_cny"] < report["modes"]["baseline"]["cost_micro_cny"]
    assert report["modes"]["candidate"]["seconds"]["n"] == 12
    assert report["price_version"] == suite["price_book"]["version"]
    assert all(row["cost_delta_micro_cny"] < 0 for row in report["paired"])


def test_unknown_cache_or_unknown_auxiliary_model_cost_is_not_zero():
    suite, rows = paired_trials()
    rows[0]["usage"].pop("prompt_cache_hit_tokens")
    assert economicGate(rows, suite, require_gain=True) == ["UnknownCost"]
    assert tokenCost({"prompt_tokens": 0, "completion_tokens": 0, "prompt_cache_hit_tokens": 0},
                     suite["price_book"]["models"]["fixture"]) == 0


def test_case_tail_regression_cannot_hide_behind_a_faster_average():
    suite, rows = paired_trials()
    for row in rows:
        row["seconds"] = (.01 if row["mode"] == "baseline" else .1) if row["case"] == "a" else (100 if row["mode"] == "baseline" else 10)
    assert "CaseLatencyRegression" in economicGate(rows, suite, require_gain=True)


def test_tiny_savings_or_inconsistent_wins_cannot_pass_as_stable_gain():
    suite, rows = paired_trials()
    for row in rows:
        row["usage"] = {"usage_known": True, "prompt_tokens": 100, "completion_tokens": 20,
                        "prompt_cache_hit_tokens": 1 if row["mode"] == "candidate" else 0}
    assert "NoStableMeasuredGain" in economicGate(rows, suite, require_gain=True)


def v2_suite(memory, tmp_path, **options):
    suite, runner, verifier = suite_for(memory, tmp_path, **options)
    suite.update(evaluation_schema=2, repeats=3, max_case_time_ratio=5,
                 price_book={"version": "synthetic-v2", "currency": "CNY", "models": {
                     "synthetic-fixture": {"input_hit": 1, "input_miss": 1, "output": 2}}})
    return suite, runner, verifier


def test_development_gate_precedes_holdout_and_public_scorecard_withholds_details(store, tmp_path):
    async def run():
        evolution, _, candidate = await learned(store)
        suite, _, _ = v2_suite(store, tmp_path)
        identity = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], identity, tmp_path / "v2")
        report = evolution.get("report", receipt)
        assert report["accepted"] and report["development_gate"] and report["holdout_receipt"]
        splits = [row["split"] for row in report["trials"]]
        assert splits == ["development"] * 18 + ["holdout"] * 18
        public = json.loads((tmp_path / "v2/scorecard.json").read_text())
        assert len(public["trials"]) == 18 and public["holdout"]["details_withheld"]
        assert "paired" not in public["metrics"]
        assert all(row["split"] == "development" for row in public["trials"])
        await evolution.publish(candidate["id"], receipt)
        # Re-registering under another wrapper/model does not replenish the same secret cases.
        changed = copy.deepcopy(evolution.get("suite", identity))
        changed["model"] = "renamed-fixture"
        changed["repository"] = "/another/clone/of/the/same/task"
        changed["commit"] = "c" * 40  # Commit metadata changes cannot renew identical task content.
        with pytest.raises(ToolRejected, match="曝光"):
            claim(evolution, changed, "another-candidate")
    asyncio.run(run())


def test_failed_development_never_consumes_or_runs_holdout(store, tmp_path):
    async def run():
        evolution, _, candidate = await learned(store)
        suite, _, _ = v2_suite(store, tmp_path, broken=True)
        identity = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], identity, tmp_path / "failed-dev")
        report = evolution.get("report", receipt)
        assert not report["accepted"] and not report["development_gate"] and report["holdout_receipt"] is None
        assert len(report["trials"]) == 18 and not evolution.records("holdout-intent")
        with pytest.raises(ToolRejected):
            await evolution.publish(candidate["id"], receipt)
    asyncio.run(run())


def test_holdout_crash_intent_consumes_exposure_and_cannot_be_reset_by_case_ids(store, tmp_path):
    async def run():
        evolution, _, _ = await learned(store)
        suite, _, _ = v2_suite(store, tmp_path)
        identity = evolution.registerSuite(suite)
        frozen = evolution.get("suite", identity)
        claim(evolution, frozen, "crashed-before-running")
        changed = copy.deepcopy(frozen)
        for case in changed["cases"]:
            case["id"] += "-renamed"
        with pytest.raises(ToolRejected, match="曝光"):
            claim(evolution, changed, "retry")
    asyncio.run(run())


def test_production_protocol_requires_prices_and_repetitions(store, tmp_path):
    async def run():
        evolution, _, _ = await learned(store)
        suite, _, _ = v2_suite(store, tmp_path)
        suite["repeats"] = 1
        with pytest.raises(ValueError, match="three"):
            evolution.registerSuite(suite)
        suite["repeats"] = 3
        del suite["price_book"]
        with pytest.raises(ValueError, match="price book"):
            evolution.registerSuite(suite)
    asyncio.run(run())
