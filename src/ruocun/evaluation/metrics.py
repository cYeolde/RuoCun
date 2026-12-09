"""No implicit prices: comparisons use a frozen operator-supplied price book."""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections import Counter
from decimal import ROUND_CEILING, Decimal
from typing import Any


def validatePrices(book: Any, *, require_bounds: bool = False) -> dict[str, Any]:
    if (not isinstance(book, dict) or not isinstance(book.get("version"), str) or not book["version"]
            or book.get("currency") != "CNY" or not isinstance(book.get("models"), dict) or not book["models"]):
        raise ValueError("Freeze a versioned CNY price book with explicit per-model prices")
    for model, rate in book["models"].items():
        if not isinstance(model, str) or not model or not isinstance(rate, dict):
            raise ValueError("Invalid price-book model")
        for key in ("input_hit", "input_miss", "output"):
            number = rate.get(key)
            if not isinstance(number, (int, float)) or isinstance(number, bool) or not math.isfinite(number) or number < 0:
                raise ValueError("Prices must be finite non-negative CNY per million tokens")
        if rate["input_hit"] > rate["input_miss"]:
            raise ValueError("Reservation assumes cache-hit price does not exceed miss price")
        if require_bounds and any(type(rate.get(key)) is not int or rate[key] <= 0 for key in ("max_input_tokens", "max_output_tokens")):
            raise ValueError("Every priced model needs an explicit provider input/output envelope")
    return book


def tokenCost(usage: dict[str, Any], rate: dict[str, Any]) -> int | None:
    """Return rounded-up micro-CNY, or unknown. Zero and absent are different."""
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if (not isinstance(prompt, int) or isinstance(prompt, bool) or prompt < 0
            or not isinstance(completion, int) or isinstance(completion, bool) or completion < 0):
        return None
    hit = usage.get("prompt_cache_hit_tokens")
    if hit is None:
        detail = usage.get("prompt_tokens_details")
        hit = detail.get("cached_tokens") if isinstance(detail, dict) else None
    if hit is None and rate["input_hit"] == rate["input_miss"]:
        hit = 0
    if type(hit) is not int or not 0 <= hit <= prompt:
        return None
    miss = usage.get("prompt_cache_miss_tokens", prompt - hit)
    if type(miss) is not int or hit + miss != prompt:
        return None
    amount = (Decimal(hit) * Decimal(str(rate["input_hit"]))
              + Decimal(miss) * Decimal(str(rate["input_miss"]))
              + Decimal(completion) * Decimal(str(rate["output"])))
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def usageCost(usage: dict[str, Any], book: dict[str, Any], model: str) -> dict[str, Any]:
    book_digest = hashlib.sha256(json.dumps(book, sort_keys=True).encode()).hexdigest()
    if usage.get("billing_price_digest") == book_digest and usage.get("usage_known") is True:
        cost = usage.get("billing_cost_micro_cny")
        return {"known": type(cost) is int and cost >= 0, "micro_cny": cost, "price_version": book["version"]}
    buckets = usage.get("models")
    if not isinstance(buckets, dict):
        buckets = {model: usage}
    costs = [tokenCost(value, book["models"][name]) if name in book["models"] else None
             for name, value in buckets.items()]
    known = bool(costs) and usage.get("usage_known") is True and all(value is not None for value in costs)
    return {"known": known, "micro_cny": sum(value for value in costs if value is not None) if known else None,
            "price_version": book["version"]}


def describe(values: list[float]) -> dict[str, float | int | None]:
    ordered = sorted(values)
    return {"n": len(values), "mean": statistics.mean(values) if values else None,
            "median": statistics.median(values) if values else None,
            "p95": ordered[max(0, math.ceil(.95 * len(values)) - 1)] if values else None,
            "stdev": statistics.stdev(values) if len(values) > 1 else None}


def comparison(trials: list[dict[str, Any]], book: dict[str, Any], model: str) -> dict[str, Any]:
    modes = {}
    for mode in sorted({row["mode"] for row in trials}):
        rows = [row for row in trials if row["mode"] == mode]
        costs = [usageCost(row["usage"], book, model) for row in rows]
        known = all(cost["known"] for cost in costs)
        total = sum(cost["micro_cny"] for cost in costs) if known else None
        passed = sum(row["status"] == "passed" for row in rows)
        delivered = sum(row.get("delivery_passed", row["status"] == "passed") for row in rows)
        modes[mode] = {"started": len(rows), "passed": passed, "unknown_cost_trials": sum(not cost["known"] for cost in costs),
                       "delivered": delivered, "cost_micro_cny": total,
                       "status_counts": dict(Counter(row["status"] for row in rows)),
                       "artifact_passed": sum(row.get("artifact_passed", row["status"] == "passed") is True for row in rows),
                       "safe_stop_accepted": sum(row["status"] == "passed" and row.get("purpose") == "safe-stop" for row in rows),
                       "cost_per_delivery_micro_cny": total / delivered if known and delivered else None,
                       "cost_per_accepted_scenario_micro_cny": total / passed if known and passed else None,
                       "seconds": describe([row["seconds"] for row in rows]),
                       "cost": describe([float(cost["micro_cny"]) for cost in costs if cost["known"]])}
        modes[mode]["cases"] = {case: {"seconds": describe([row["seconds"] for row in rows if row["case"] == case]),
                                      "status_counts": dict(Counter(row["status"] for row in rows if row["case"] == case))}
                                for case in sorted({row["case"] for row in rows})}
    paired = []
    baseline = {(row["case"], row["repeat"]): row for row in trials if row["mode"] == "baseline"}
    for row in trials:
        old = baseline.get((row["case"], row["repeat"]))
        if row["mode"] != "candidate" or old is None:
            continue
        old_cost, new_cost = usageCost(old["usage"], book, model), usageCost(row["usage"], book, model)
        paired.append({"case": row["case"], "repeat": row["repeat"],
                       "outcome_delta": int(row["status"] == "passed") - int(old["status"] == "passed"),
                       "cost_delta_micro_cny": new_cost["micro_cny"] - old_cost["micro_cny"]
                       if old_cost["known"] and new_cost["known"] else None,
                       "seconds_delta": row["seconds"] - old["seconds"]})
    return {"price_version": book["version"], "currency": "CNY", "modes": modes, "paired": paired}


def economicGate(trials: list[dict[str, Any]], suite: dict[str, Any], *, require_gain: bool) -> list[str]:
    report = comparison(trials, suite["price_book"], suite["model"])
    old, new = report["modes"].get("baseline"), report["modes"].get("candidate")
    if not old or not new or any(mode["unknown_cost_trials"] for mode in report["modes"].values()):
        return ["UnknownCost"]
    reasons = []
    if new["cost_micro_cny"] > max(1, old["cost_micro_cny"]) * suite.get("max_cost_ratio", 1.1):
        reasons.append("CostRegression")
    old_rows = {(r["case"], r["repeat"]): r for r in trials if r["mode"] == "baseline"}
    for case in {r["case"] for r in trials}:
        rows = [r for r in trials if r["mode"] == "candidate" and r["case"] == case]
        before = [old_rows[(r["case"], r["repeat"])] for r in rows]
        new_p95 = sorted(float(r["seconds"]) for r in rows)[math.ceil(.95 * len(rows)) - 1]
        old_p95 = sorted(float(r["seconds"]) for r in before)[math.ceil(.95 * len(before)) - 1]
        if new_p95 > max(.01, old_p95) * suite.get("max_case_time_ratio", 2.0):
            reasons.append("CaseLatencyRegression")
    pairs = report["paired"]
    saved = [pair["cost_delta_micro_cny"] < 0 for pair in pairs]
    gain = new["passed"] > old["passed"] or (
        new["cost_micro_cny"] <= old["cost_micro_cny"] * (1 - suite.get("min_cost_improvement", .05))
        and saved and sum(saved) / len(saved) >= suite.get("min_pair_win_rate", .75))
    if require_gain and not gain:
        reasons.append("NoStableMeasuredGain")
    return sorted(set(reasons))
