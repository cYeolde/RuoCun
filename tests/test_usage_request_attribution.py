"""实际请求入口的合成回归：重试、迟到回包和独立维护。"""

import asyncio
import json
import sqlite3
from unittest.mock import patch

from ruocun.client.client import HttpResponse, runStreamAttempt
from ruocun.client.resilient import streamChatResilient
from ruocun.session.usage_scope import SessionUsage, isolated_usage, track_model_task

OPTIONS = {"model": "deepseek-flash", "baseUrl": "https://api.deepseek.com", "apiKey": "synthetic",
           "messages": [], "maxRetries": 0, "retryDelayMs": 0}
STAMP = 1796090400  # 2026-12-01 10:00 北京时间
USAGE = {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 800, "prompt_cache_miss_tokens": 200,
         "completion_tokens": 50}


def stream(_url, _headers, _body):
    parts = [{"choices": [{"delta": {"content": "ok"}}], "created": STAMP, "model": "deepseek-flash"},
             {"usage": USAGE}, {"usage": USAGE}]
    return HttpResponse(200, {}, [b"".join(b"data: " + json.dumps(p).encode() + b"\n\n" for p in parts)])


def test_late_child_keeps_its_original_turn(tmp_path):
    async def exercise():
        with isolated_usage():
            usage = SessionUsage(tmp_path / "usage.db", has_history=False)
            await asyncio.to_thread(runStreamAttempt, OPTIONS, transport=stream, env={})
            usage.accept("first")
            release = asyncio.Event()

            async def child():
                await release.wait()
                await asyncio.to_thread(runStreamAttempt, OPTIONS, transport=stream, env={})

            child_task = asyncio.create_task(child())
            track_model_task(child_task)
            usage.accept("second")
            await asyncio.to_thread(runStreamAttempt, OPTIONS, transport=stream, env={})
            assert usage.summary("first")["settling"] is True
            assert usage.summary("second")["settling"] is False
            release.set()
            await child_task
            assert usage.summary("first")["requestCount"] == usage.summary("second")["requestCount"] == 1
            assert not usage.summary("first")["settling"]
            assert usage.latest == "second" and usage.summary(None)["requestCount"] == 3
            assert usage.summary(None)["cachePercent"] == 80
            assert usage.ledger.maintenance_summary()["requestCount"] == 1
            assert usage.summary("first")["costCNY"] == 0.000832

    with patch("ruocun.session.turn_usage.time", return_value=STAMP):
        asyncio.run(exercise())


def test_nonstream_fallback_tracks_uncertain_attempt_separately(tmp_path):
    def transport(_url, _headers, body):
        if json.loads(body)["stream"]:
            raise ConnectionResetError("synthetic reset")
        data = {"choices": [{"message": {"content": "ok"}}], "usage": USAGE, "created": STAMP}
        return HttpResponse(200, {}, [json.dumps(data).encode()])

    async def exercise():
        with isolated_usage():
            tracking = SessionUsage(tmp_path / "usage.db", has_history=False)
            tracking.accept("retry")
            result = await asyncio.to_thread(streamChatResilient, OPTIONS, transport=transport, env={})
            assert result.status == "complete" and result.fallback_used
            row = tracking.summary("retry")
            assert row["requestCount"] == 2 and row["missingCostRequests"] == 1
            assert row["knownCacheRequests"] == 1 and row["pendingRequests"] == 0
            assert row["costCNY"] == 0.000832

    with patch("ruocun.session.turn_usage.time", return_value=STAMP):
        asyncio.run(exercise())


def test_hard_budget_keeps_confirmed_cost_during_a_transient_read_error(tmp_path):
    from ruocun.session.session import Session

    async def exercise():
        with isolated_usage():
            tracking = SessionUsage(tmp_path / "usage.db", has_history=False)
            session = Session("", "deepseek-flash")
            session.budgetCNY = 0.0005
            session.process_cost = lambda: tracking.process_cost(session.reference_cost)
            tracking.accept("first")
            await asyncio.to_thread(runStreamAttempt, OPTIONS, transport=stream, env={})
            assert session.overBudget()
            with patch.object(tracking.ledger, "summary", side_effect=sqlite3.OperationalError("synthetic")):
                assert session.overBudget() and tracking.summary(None)["unavailable"]
            assert session.overBudget() and not tracking.summary(None)["unavailable"]

    with patch("ruocun.session.turn_usage.time", return_value=STAMP):
        asyncio.run(exercise())


def test_resuming_old_session_with_empty_sidecar_marks_missing_history(tmp_path):
    async def exercise():
        with isolated_usage():
            path = tmp_path / "usage.db"
            path.touch()
            tracking = SessionUsage(path, has_history=True)
            assert tracking.summary(None)["legacyPartial"] and tracking.summary(None)["costCNY"] is None
            new_path = tmp_path / "new.db"
            SessionUsage(new_path, has_history=False)
            assert not SessionUsage(new_path, has_history=True).summary(None)["legacyPartial"]

    asyncio.run(exercise())
