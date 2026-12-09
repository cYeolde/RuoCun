from __future__ import annotations

import hashlib
from dataclasses import replace

from ruocun.agent.foreground_recovery import recoverForegroundBatch, recoveryBinding
from ruocun.session.contract import (
    AcceptedInput,
    Checkpoint,
    DbOwner,
    Intent,
    ProcessIdentity,
    RecoveryView,
    RunRecord,
    RunRef,
    ToolRecord,
    ToolRef,
)
from ruocun.session.inputs import packQueuedInput


def test_recover_foreground_batch_requires_matching_receipt_and_binding():
    source = AcceptedInput("input-1", 1, packQueuedInput("synthetic input", human=True), (), "consumed")
    args = '{"command":"probe"}'
    assistant = {"role": "assistant", "tool_calls": [{
        "id": "call-1", "type": "function", "function": {"name": "Bash", "arguments": args},
    }]}
    result = {"role": "tool", "tool_call_id": "call-1", "content": "recorded output"}
    messages = ({"role": "user", "content": "synthetic input"}, assistant, result)

    owner = DbOwner("session-1", "workspace", "instance-1", 2, ProcessIdentity("host", "boot", 42, "start"))
    checkpoint = Checkpoint("session-1", messages, "model", "normal", "title", 3, (source,), (), {}, "running", 3)
    ref = ToolRef("main", "call-1")
    run_ref = RunRef("task-1", "run-1")
    args_digest = hashlib.sha256(args.encode("utf-8")).hexdigest()
    intent = Intent(ref, run_ref, "Bash", args, args_digest, True, "approved", "policy", 1, "created")
    record = ToolRecord(ref, "Bash", args, "result_committed", "recorded output", intent, None)
    run = RunRecord(run_ref, "shell", "completed", False, {
        "storage_link_version": 1, "phase": "terminal", "receipt_digest": hashlib.sha256(b"receipt").hexdigest(),
        "runner_identity": {"host": "host", "boot": "boot", "pid": 43, "start": "runner-start"},
        "closed": True, "code": 0,
    })
    binding = recoveryBinding("synthetic-key", "model", "workspace")
    marker = {"binding": binding, "calls": ["call-1"], "turns": 1, "input": "input-1", "owner_epoch": 1}
    view = RecoveryView(owner, checkpoint, (record,), (run,), (), (), foreground_recovery=marker)

    assert recoverForegroundBatch(view, messages, binding, 8) == (source, 1)
    assert recoverForegroundBatch(view, messages, recoveryBinding("rotated-key", "model", "workspace"), 8) is None
    assert recoverForegroundBatch(view, messages, binding, 1) is None
    assert recoverForegroundBatch(replace(view, foreground_recovery=None), messages, binding, 8) is None
    new_marker = {**marker, "owner_epoch": 2}
    assert recoverForegroundBatch(replace(view, foreground_recovery=new_marker), messages, binding, 8) is None
    assert recoverForegroundBatch(replace(view, runs=(replace(run, cancel_requested=True),)), messages, binding, 8) is None
    assert recoverForegroundBatch(replace(view, runs=(replace(run, status="unknown"),)), messages, binding, 8) is None
    missing_receipt = replace(run, snapshot={"storage_link_version": 1})
    assert recoverForegroundBatch(replace(view, runs=(missing_receipt,)), messages, binding, 8) is None
    user_run = replace(run, snapshot={**run.snapshot, "resolved_by_user": True})
    assert recoverForegroundBatch(replace(view, runs=(user_run,)), messages, binding, 8) is None

    unresolved = replace(record, state="outcome_unknown", result=None)
    assert recoverForegroundBatch(replace(view, tool_records=(unresolved,)), messages, binding, 8) is None
    user_evidence = replace(record, decision_ref="user-decision-1")
    assert recoverForegroundBatch(replace(view, tool_records=(user_evidence,)), messages, binding, 8) is None
    assert recoverForegroundBatch(view, (*messages, {"role": "assistant", "content": "done"}), binding, 8) is None

    reused_call = {**assistant, "tool_calls": [{
        "id": "call-1", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"different"}'},
    }]}
    assert recoverForegroundBatch(view, (messages[0], reused_call, result), binding, 8) is None
