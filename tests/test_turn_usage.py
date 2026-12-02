"""逐轮用量使用合成服务商回包和独立 SQLite 文件，覆盖旧会话与迟到回包。"""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from ruocun.session import turn_usage
from ruocun.session.official_pricing import BEIJING, is_official, official_prices
from ruocun.session.turn_usage import UsageLedger

OFFICIAL = "https://api.deepseek.com/v1"


def stamp(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=BEIJING).timestamp())


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(turn_usage, "time", lambda: stamp("2026-12-01T10:00:00"))
    return UsageLedger(tmp_path / "usage.sqlite")


@pytest.mark.skipif(os.name != "nt", reason="Windows SQLite 的普通路径与日志后缀上限")
def test_ledger_reopens_after_writing_an_extended_local_path(tmp_path):
    name = "model-usage.sqlite3"
    parent = tmp_path
    while len(str(parent / name).encode("utf-16-le")) // 2 < 252:
        parent /= "合成账本目录_0123456789"
    path = parent / name
    ledger = UsageLedger(path)
    attempt = ledger.begin_attempt("turn", "deepseek-v4-flash", OFFICIAL)
    ledger.finish_attempt(attempt, {"prompt_tokens": 10, "completion_tokens": 5, "prompt_cache_hit_tokens": 8})
    restored = UsageLedger(path).summary("turn")
    assert restored["cachePercent"] == 80 and restored["costCNY"] > 0


def test_cost_cache_and_supported_aliases(ledger):
    one = ledger.begin_attempt("a", "deepseek-v4-flash-vision-exp", OFFICIAL)
    raw = {"prompt_tokens": 1_000_000, "completion_tokens": 100_000, "prompt_cache_hit_tokens": 900_000,
           "prompt_cache_miss_tokens": 100_000, "prompt_tokens_details": {"cached_tokens": 900_000}}
    ledger.finish_attempt(one, raw, served_model="DeepSeek-V4.1-Flash-1017")
    ledger.finish_attempt(one, raw)
    two = ledger.begin_attempt("b", "deepseek-v4-pro", OFFICIAL)
    ledger.finish_attempt(two, {"input_tokens": 100_000, "output_tokens": 0, "input_tokens_details": {"cached_tokens": 0}})
    assert ledger.summary("a")["costCNY"] == pytest.approx(1.036)
    assert ledger.summary("b")["cachePercent"] == 0
    whole = ledger.summary(None)
    assert whole["costCNY"] == pytest.approx(1.936)
    assert whole["cachePercent"] == pytest.approx(900_000 / 1_100_000 * 100)
    assert whole["knownCacheRequests"] == whole["officialCostRequests"] == whole["requestCount"] == 2


def test_pending_unknown_late_and_rejected(ledger):
    late = ledger.begin_attempt("early", "deepseek-flash", OFFICIAL)
    ledger.remember_turn("next")
    assert ledger.summary("early")["costCNY"] is None
    assert ledger.summary("early")["pendingRequests"] == 1
    reopened = UsageLedger(ledger.path, legacy=True)
    reopened.recover_pending()
    assert reopened.summary("early")["pendingRequests"] == 0
    assert reopened.summary("early")["unknownRequests"] == reopened.summary("early")["missingCostRequests"] == 1
    assert reopened.summary(None)["legacyPartial"] is False
    reopened.finish_attempt(late, {"prompt_tokens": 7, "completion_tokens": 3, "prompt_cache_miss_tokens": 5})
    reopened.finish_attempt(late, None)
    denied = reopened.begin_attempt("next", "deepseek-flash", OFFICIAL)
    reopened.finish_attempt(denied, None, rejected=True)
    assert reopened.summary("early")["cacheHitTokens"] == 2
    assert reopened.summary("next")["requestCount"] == 0
    assert reopened.summary("next")["rejectedRequests"] == 1
    assert reopened.summary("next")["costCNY"] == 0
    assert reopened.latest_turn() == "next"


def test_missing_conflicting_fields_and_legacy(ledger, tmp_path):
    other = UsageLedger(tmp_path / "legacy.sqlite", legacy=True)
    assert other.summary(None)["legacyPartial"] and other.summary(None)["costCNY"] is None
    assert other.summary("historical")["costCNY"] is None
    examples = [
        {"prompt_tokens": 10, "completion_tokens": 2},
        {"prompt_tokens": 10, "completion_tokens": 2, "prompt_cache_hit_tokens": 8, "prompt_cache_miss_tokens": 3},
        {"prompt_tokens": 10, "completion_tokens": 2, "prompt_cache_hit_tokens": 8,
         "prompt_tokens_details": {"cached_tokens": 9}},
        {"prompt_tokens": 10, "completion_tokens": 2, "prompt_cache_hit_tokens": True},
    ]
    for raw in examples:
        attempt = ledger.begin_attempt("x", "deepseek-flash", OFFICIAL)
        ledger.finish_attempt(attempt, raw)
    row = ledger.summary("x")
    assert row["requestCount"] == row["missingCostRequests"] == 4
    assert row["costCNY"] is None and row["cachePercent"] is None and row["knownCacheRequests"] == 0
    assert row["inputTokens"] == 40
    known = ledger.begin_attempt("x", "deepseek-flash", OFFICIAL)
    ledger.finish_attempt(known, {"prompt_tokens": 20, "completion_tokens": 1, "prompt_cache_hit_tokens": 5})
    assert ledger.summary("x")["cachePercent"] == 25 and ledger.summary("x")["knownCacheRequests"] == 1


def test_receipt_can_enrich_once_and_conflicts_remain_unknown(ledger):
    attempt = ledger.begin_attempt("a", "deepseek-v4-pro", OFFICIAL)
    ledger.finish_attempt(attempt, {"prompt_tokens": 100, "completion_tokens": 1})
    assert ledger.summary("a")["missingCostRequests"] == 1
    ledger.finish_attempt(attempt, {"prompt_tokens": 100, "completion_tokens": 1, "prompt_cache_hit_tokens": 80})
    assert ledger.summary("a")["cachePercent"] == 80 and ledger.summary("a")["costCNY"] is not None
    ledger.finish_attempt(attempt, {"prompt_tokens": 100, "completion_tokens": 1, "prompt_cache_hit_tokens": 81})
    assert ledger.summary("a")["cachePercent"] is None and ledger.summary("a")["costCNY"] is None


def test_output_and_total_conflicts_preserve_independent_cache_counts(ledger):
    raw = {"prompt_tokens": 100, "prompt_cache_hit_tokens": 80, "prompt_cache_miss_tokens": 20,
           "completion_tokens": 10, "total_tokens": 120}
    assert turn_usage.cache_counts(raw) == (80, 100)
    inconsistent_total = ledger.begin_attempt("a", "deepseek-flash", OFFICIAL)
    ledger.finish_attempt(inconsistent_total, raw)
    assert ledger.summary("a")["costCNY"] is None and ledger.summary("a")["cachePercent"] == 80
    second = ledger.begin_attempt("b", "deepseek-flash", OFFICIAL)
    ledger.finish_attempt(second, {**raw, "total_tokens": 110})
    ledger.finish_attempt(second, {"completion_tokens": 11})
    ledger.finish_attempt(second, {"completion_tokens": 10})
    totals = ledger.summary(None)
    assert totals["knownCacheRequests"] == totals["missingCostRequests"] == 2
    assert totals["cacheHitTokens"] == 160 and totals["cacheInputTokens"] == 200
    assert totals["outputTokens"] == 10


def test_shared_turns_maintenance_and_concurrent_writers(ledger):
    for turn in ("first", "second", "third"):
        ledger.remember_turn(turn)
    ledger.combine_turns(["first", "second"])
    ledger.combine_turns(["first", "second"])
    def record(index):
        turn = None if index == 0 else "first"
        attempt = ledger.begin_attempt(turn, "my-model", "https://gateway.invalid/")
        ledger.finish_attempt(attempt, {"prompt_tokens": 8, "prompt_cache_hit_tokens": 2, "completion_tokens": 1})
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(record, range(16)))
    assert ledger.recent_turns() == ["third", "second"]
    assert ledger.summary("first") == ledger.summary("second")
    assert ledger.summary("second")["sharedInputs"] == 2
    assert ledger.summary("second")["requestCount"] == 15
    assert ledger.maintenance_summary()["requestCount"] == 1
    assert ledger.summary(None)["compatibilityCostRequests"] == 16
    with pytest.raises(ValueError):
        ledger.combine_turns(["second", "third"])


def test_shared_background_followup_billed_once_and_linked_to_each_origin(ledger):
    raw = {"prompt_tokens": 1_000_000, "completion_tokens": 0, "prompt_cache_hit_tokens": 1_000_000}
    for owner in ("a", "b"):
        ledger.finish_attempt(ledger.begin_attempt(owner, "deepseek-flash", OFFICIAL), raw)
    joint = ledger.begin_attempt(None, "deepseek-v4-pro", OFFICIAL, shared_turns=("a", "a", "b"))
    assert ledger.shared_summary()["pendingRequests"] == 1 and ledger.maintenance_summary()["requestCount"] == 0
    ledger.finish_attempt(joint, raw)
    ledger.finish_attempt(joint, raw)
    ledger.finish_attempt(ledger.begin_attempt(None, "deepseek-flash", OFFICIAL), raw)
    restored = UsageLedger(ledger.path)
    for owner in ("a", "b"):
        row = restored.summary(owner)
        assert row["costCNY"] == pytest.approx(.04) and row["sharedCostRequests"] == 1
    shared = restored.shared_summary()
    assert shared["requestCount"] == 1 and shared["costCNY"] == pytest.approx(.30)
    assert restored.maintenance_summary()["costCNY"] == pytest.approx(.04)
    whole = restored.summary(None)
    assert whole["requestCount"] == 4 and whole["sharedCostRequests"] == 1
    assert whole["costCNY"] == pytest.approx(.42) and whole["cacheInputTokens"] == 4_000_000


@pytest.mark.parametrize(("value", "band"), [
    ("2026-12-01T08:59:59", "official-offpeak"), ("2026-12-01T09:00:00", "official-peak"),
    ("2026-12-01T12:00:00", "official-offpeak"), ("2026-12-01T14:00:00", "official-peak"),
    ("2026-12-01T18:00:00", "official-offpeak"), ("2026-10-01T10:30:00", "official-offpeak"),
    ("2026-10-10T15:00:00", "official-offpeak"), ("2027-02-08T10:00:00", "official-offpeak"),
    ("2026-08-16T12:00:00", "unknown-time"), ("2028-01-03T15:00:00", "unknown-time"),
])
def test_official_time_and_holidays(value, band):
    at = stamp(value)
    assert official_prices("pro", at, at, at)[0] == band


def test_time_boundary_and_server_timestamp_survive_duplicate(ledger):
    attempt = ledger.begin_attempt("x", "deepseek-flash", OFFICIAL)
    raw = {"input_tokens": 10, "output_tokens": 1, "input_tokens_details": {"cached_tokens": 0}}
    ledger.finish_attempt(attempt, raw, server_time=stamp("2026-12-01T08:59:59"))
    ledger.finish_attempt(attempt, raw)
    assert ledger.summary("x")["costCNY"] is None
    assert ledger.summary("x")["cachePercent"] == 0
    assert official_prices("flash", stamp("2026-12-01T08:59"), stamp("2026-12-01T18:01"), None)[1] is None
    assert official_prices("flash", stamp("2026-12-01T18:00"), stamp("2026-12-02T08:59"), None)[0] == "official-offpeak"


def test_official_endpoint_model_and_private_values(ledger):
    assert is_official("https://api.deepseek.com:443/v1/")
    assert not is_official("https://api.deepseek.com.example.invalid")
    assert not is_official("https://synthetic-credential@api.deepseek.com")
    assert not is_official("http://api.deepseek.com")
    for host in (OFFICIAL, "https://private-gateway.invalid/endpoint"):
        attempt = ledger.begin_attempt(None, "synthetic-user-model", host)
        ledger.finish_attempt(attempt, {"prompt_tokens": 1, "completion_tokens": 1, "prompt_cache_hit_tokens": 0,
                                        "private-note": "synthetic-body"})
    total = ledger.maintenance_summary()
    assert total["missingCostRequests"] == total["compatibilityCostRequests"] == 1
    stored = ledger.path.read_bytes()
    assert not any(word in stored for word in (b"private-gateway", b"synthetic-user-model", b"synthetic-body"))
