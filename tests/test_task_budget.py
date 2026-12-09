"""Synthetic HTTP and real process death: no paid requests."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ruocun.client.client import HttpResponse
from ruocun.client.resilient import ResilientContext, streamChatResilient
from ruocun.memory.evaluation import _usage
from ruocun.session.task_budget import (
    CONFIG_ENV,
    TaskBudget,
    TaskBudgetError,
    TaskBudgetUnknown,
    bindTaskBudget,
)


def price_book():
    return {"version": "synthetic-2026-12-09", "currency": "CNY", "models": {"fixture": {
        "input_hit": .1, "input_miss": 1, "output": 2, "max_input_tokens": 1000, "max_output_tokens": 100}}}


def config(tmp_path, limit=.01, unbilled=()):
    root = tmp_path / "operator"
    root.mkdir(exist_ok=True)
    file = root / "task-budget-config.json"
    file.write_text(json.dumps({"task_id": "one-task", "limit_cny": limit, "price_book": price_book(),
                                "unbilled_http_statuses": list(unbilled)}))
    file.chmod(0o600)
    return file


BODY = {"model": "fixture", "max_tokens": 100, "stream": True, "messages": [{"role": "user", "content": "hi"}]}
USAGE = {"prompt_tokens": 100, "completion_tokens": 10, "prompt_cache_hit_tokens": 50, "prompt_cache_miss_tokens": 50}


def complete():
    data = [{"choices": [{"delta": {"content": "done"}, "finish_reason": None}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": USAGE}]
    return HttpResponse(200, {}, [("".join("data: " + json.dumps(row) + "\n\n" for row in data) + "data: [DONE]\n\n").encode()])


def opts():
    return {"model": "fixture", "baseUrl": "https://synthetic.invalid/v1", "apiKey": "synthetic",
            "maxTokens": 100, "maxRetries": 1, "retryDelayMs": 0,
            "messages": [{"role": "user", "content": "hi"}]}


def test_shared_reservation_settlement_and_restart_never_reset_spending(tmp_path):
    file = config(tmp_path, .0015)
    first, child = TaskBudget(file), TaskBudget(file)
    request, _ = first.reserve(BODY)
    with pytest.raises(TaskBudgetError, match="余额"):
        child.reserve(BODY)
    first.settle(request, USAGE)
    first.settle(request, USAGE)
    assert TaskBudget(file).status()["settled_micro_cny"] == 75
    another, _ = child.reserve(BODY)
    child.settle(another, USAGE)
    assert first.status()["settled_micro_cny"] == 150 and not first.status()["held_micro_cny"]


def test_parallel_children_cannot_double_allocate_the_same_money(tmp_path):
    file = config(tmp_path, .0012)
    TaskBudget(file)
    def reserve(_):
        try:
            return TaskBudget(file).reserve(BODY)[0]
        except TaskBudgetError:
            return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(reserve, range(16)))
    assert sum(value is not None for value in results) == 1
    assert TaskBudget(file).status()["held_micro_cny"] == 1200


def test_real_crashed_owner_is_unknown_not_an_expired_free_reservation(tmp_path):
    file = config(tmp_path)
    code = "from pathlib import Path;from ruocun.session.task_budget import TaskBudget;import os,json;" \
           "TaskBudget(Path(os.environ['BUDGET_FILE'])).reserve(json.loads(os.environ['REQUEST_BODY']));os._exit(0)"
    result = subprocess.run([sys.executable, "-c", code], env={**os.environ, "BUDGET_FILE": str(file),
                            "REQUEST_BODY": json.dumps(BODY)}, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    budget = TaskBudget(file)
    assert budget.status()["requests"][0]["status"] == "unknown"
    with pytest.raises(TaskBudgetUnknown):
        budget.reserve(BODY)
    assert budget.status()["requests"][0]["status"] == "unknown"
    assert budget.status()["held_micro_cny"] == 1200


def test_unknown_usage_blocks_new_calls_until_explicit_external_reconciliation(tmp_path):
    file = config(tmp_path)
    budget = TaskBudget(file)
    request, _ = budget.reserve(BODY)
    with pytest.raises(TaskBudgetUnknown):
        budget.settle(request, None)
    with pytest.raises(TaskBudgetUnknown):
        TaskBudget(file).reserve(BODY)
    receipt = tmp_path / "provider-receipt.json"
    receipt.write_text(json.dumps({"request_id": request, "provider_receipt": "synthetic-provider-id",
                                  "model": "fixture", "usage": USAGE}))
    receipt.chmod(0o600)
    budget.reconcile(request, receipt)
    assert budget.status()["settled_micro_cny"] == 75
    assert budget.reserve(BODY)[0]


def test_provider_envelope_breach_is_recorded_and_blocks_further_spending(tmp_path):
    budget = TaskBudget(config(tmp_path))
    request, _ = budget.reserve(BODY)
    with pytest.raises(TaskBudgetUnknown):
        budget.settle(request, {**USAGE, "completion_tokens": 10000})
    assert budget.status()["requests"][0]["cost_micro_cny"] > 1200
    with pytest.raises(TaskBudgetUnknown):
        budget.reserve(BODY)


def test_main_session_resume_restores_binding_and_rejects_new_price_version(tmp_path):
    file = config(tmp_path)
    workspace, session = tmp_path / "workspace", tmp_path / "session"
    workspace.mkdir()
    session.mkdir()
    bindTaskBudget(session, {CONFIG_ENV: str(file)}, workspace)
    restored = {}
    bindTaskBudget(session, restored, workspace)
    assert restored[CONFIG_ENV] == str(file)
    value = json.loads(file.read_text())
    value["limit_cny"] = 10
    file.write_text(json.dumps(value))
    with pytest.raises(TaskBudgetError, match="改变"):
        bindTaskBudget(session, restored, workspace)


@pytest.mark.parametrize("patch", [{"n": 2}, {"model": "unpriced"}, {"max_tokens": 101},
                                   {"modalities": ["text", "audio"]}, {"service_tier": "priority"},
                                   {"tools": [{"type": "web_search"}]},
                                   {"messages": [{"content": [{"type": "image_url", "image_url": {"url": "data:..."}}]}]}])
def test_unbounded_or_unpriced_wire_request_is_rejected_before_send(tmp_path, patch):
    budget = TaskBudget(config(tmp_path))
    with pytest.raises(TaskBudgetError):
        budget.reserve({**BODY, **patch})
    assert not budget.status()["requests"]


def test_each_physical_retry_is_billed_and_cache_ledger_uses_actual_prices(tmp_path):
    file = config(tmp_path, unbilled=[429])
    calls = []
    def send(url, headers, body):
        calls.append(json.loads(body))
        return HttpResponse(429, {"retry-after": "0"}, []) if len(calls) == 1 else complete()
    response = streamChatResilient(opts(), transport=send, env={CONFIG_ENV: str(file)},
                                  context=ResilientContext(sleep=lambda _: None, jitter_ms=lambda: 0))
    assert response.status == "complete" and len(calls) == 2
    ledger = TaskBudget(file).status()
    assert len(ledger["requests"]) == 2 and ledger["settled_micro_cny"] == 75
    assert all(row["status"] == "settled" for row in ledger["requests"])
    usage = _usage(file.parent)
    assert usage["usage_records"] == 2 and usage["usage_known"] and usage["billing_cost_micro_cny"] == 75


def test_disconnect_without_usage_never_automatically_retries_or_falls_back(tmp_path):
    file = config(tmp_path)
    calls = []
    def send(*args):
        calls.append(1)
        return HttpResponse(200, {}, [b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'])
    response = streamChatResilient(opts(), transport=send, env={CONFIG_ENV: str(file)})
    assert response.status == "failed" and isinstance(response.error_exception, TaskBudgetUnknown)
    assert len(calls) == 1 and TaskBudget(file).status()["held_micro_cny"] == 1200


def test_explicit_nonstream_fallback_has_its_own_reservation(tmp_path):
    file = config(tmp_path, unbilled=[503])
    calls = []
    def send(url, headers, body):
        request = json.loads(body)
        calls.append(request)
        if request["stream"]:
            return HttpResponse(503, {}, [])
        return HttpResponse(200, {}, [json.dumps({"choices": [{"message": {"content": "fallback"},
                   "finish_reason": "stop"}], "usage": USAGE}).encode()])
    response = streamChatResilient({**opts(), "maxRetries": 0}, transport=send, env={CONFIG_ENV: str(file)})
    assert response.status == "complete" and response.fallback_used
    assert [row["stream"] for row in calls] == [True, False]
    assert len(TaskBudget(file).status()["requests"]) == 2


def test_responses_protocol_usage_is_settled_in_same_shared_ledger(tmp_path):
    from ruocun.client.budget_transport import budgetTransport
    budget = TaskBudget(config(tmp_path))
    raw = {"type": "response.completed", "response": {"usage": {"input_tokens": 100, "output_tokens": 10,
                                                                        "input_tokens_details": {"cached_tokens": 50}}}}
    send = budgetTransport(lambda *args: HttpResponse(200, {}, [("data: " + json.dumps(raw) + "\n\n").encode()]), budget)
    response = send("https://synthetic.invalid/responses", {}, json.dumps({"model": "fixture", "max_output_tokens": 100, "stream": True}).encode())
    list(response.chunks)
    assert budget.status()["settled_micro_cny"] == 75


def test_task_budget_stop_reaches_agent_loop_before_any_tool_dispatch(tmp_path):
    from dataclasses import replace

    from test_mvp_loop import Model, Registry, call, reply, run

    from ruocun.session.session import Session
    for error, expected in ((TaskBudgetError("预算不足"), "budget_limit"),
                            (TaskBudgetUnknown("费用未知"), "outcome_unknown")):
        registry = Registry()
        response = replace(reply("partial", [call()]), status="failed", error_exception=error)
        result = run(Session("SYS", "fixture", env={}), Model([response]), registry)
        assert result.status == expected and not registry.executed


def test_preflight_rejection_records_zero_charge_without_hiding_a_bill(tmp_path):
    file = config(tmp_path, .000001)
    with pytest.raises(TaskBudgetError):
        TaskBudget(file).reserve(BODY)
    usage = _usage(file.parent)
    assert usage["usage_known"] and usage["billing_cost_micro_cny"] == 0
    assert usage["billing_requests"][0]["status"] == "rejected"


def test_branch_inherits_same_task_binding_instead_of_new_allowance(tmp_path):
    from ruocun.session.task_budget import inheritTaskBudget
    file = config(tmp_path, .0012)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    parent, branch = tmp_path / "parent", tmp_path / "branch"
    parent.mkdir()
    branch.mkdir()
    bindTaskBudget(parent, {CONFIG_ENV: str(file)}, workspace)
    TaskBudget(file).reserve(BODY)
    inheritTaskBudget(parent, branch, workspace)
    env = {}
    bindTaskBudget(branch, env, workspace)
    with pytest.raises(TaskBudgetError, match="余额"):
        TaskBudget(Path(env[CONFIG_ENV])).reserve(BODY)


def test_unknown_trial_ledger_survives_temporary_workspace_cleanup(tmp_path):
    import shutil
    file = config(tmp_path)
    profile = tmp_path / "temporary-state"
    profile.mkdir()
    (profile / "task-budget-ref.json").write_text(json.dumps({"config": str(file)}))
    budget = TaskBudget(file)
    identity, _ = budget.reserve(BODY)
    with pytest.raises(TaskBudgetUnknown):
        budget.settle(identity, None)
    assert not _usage(profile)["usage_known"]
    shutil.rmtree(profile)
    assert TaskBudget(file).status()["held_micro_cny"] == 1200
    with pytest.raises(TaskBudgetUnknown):
        TaskBudget(file).reserve(BODY)


def test_cost_status_shows_shared_price_version_and_unconfirmed_reservations(tmp_path):
    import asyncio

    from test_advanced_context_runtime import _manager
    file = config(tmp_path)
    budget = TaskBudget(file)
    identity, _ = budget.reserve(BODY)
    with pytest.raises(TaskBudgetUnknown):
        budget.settle(identity, None)
    manager, *_ = _manager({CONFIG_ENV: str(file)})
    report = asyncio.run(manager.command('/cost'))
    assert '共享任务预算' in report and 'synthetic-2026-12-09' in report
    assert '预留 ¥0.001200' in report and '可预留 ¥0.000000' in report and '已暂停新增请求' in report
