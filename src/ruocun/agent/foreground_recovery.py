"""Determine whether a saved foreground tool batch can hand off to the model."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Sequence
from typing import Any

from ..session.contract import AcceptedInput, RecoveryView
from ..session.messages import projectToolResult


def recoveryBinding(key: str, *settings: Any) -> str:
    payload = json.dumps(settings, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hmac.new(key.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def recoverForegroundBatch(view: RecoveryView, messages: Sequence[dict[str, Any]], binding: str,
                           max_turns: float) -> tuple[AcceptedInput, int] | None:
    marker = view.foreground_recovery
    if (not isinstance(marker, dict) or marker.get("binding") != binding or view.pending_events
            or view.missing_attachments or any(run.status == "unknown" for run in view.runs)):
        return None
    turns, calls = marker.get("turns"), marker.get("calls")
    if type(turns) is not int or not 0 < turns < max_turns or not isinstance(calls, list) or not calls:
        return None
    if not all(isinstance(call, str) for call in calls) or len(set(calls)) != len(calls):
        return None
    latest = next((index for index in range(len(messages) - 1, -1, -1)
                   if messages[index].get("role") != "tool"), -1)
    if latest < 0 or messages[latest].get("role") != "assistant":
        return None
    assistant_calls = messages[latest].get("tool_calls", [])
    if [call.get("id") for call in assistant_calls] != calls:
        return None
    records = {record.tool_ref.tool_call_id: record for record in view.tool_records if record.tool_ref.scope == "main"}
    runs = {run.run_ref: run for run in view.runs}
    supported = False
    for call, request in zip(calls, assistant_calls, strict=True):
        record = records.get(call)
        fn = request.get("function", {})
        script = fn.get("arguments")
        if (record is None or record.intent is None or record.state != "result_committed"
                or record.result is None or record.decision_ref is not None or record.name != fn.get("name")
                or record.intent.owner_epoch != marker.get("owner_epoch") or not isinstance(script, str)
                or hashlib.sha256(script.encode("utf-8")).hexdigest() != record.intent.args_digest):
            return None
        if record.name in {"Write", "Edit"}:
            supported = True
            if record.file_evidence is None:
                return None
        elif record.name == "Bash":
            run = runs.get(record.intent.run_ref)
            if (run is None or run.kind != "shell" or run.snapshot.get("storage_link_version") != 1
                    or run.cancel_requested or run.status not in {"completed", "failed", "failed-before-grant"}
                    or run.snapshot.get("resolved_by_user") or run.snapshot.get("recovery_material_accepted")
                    or run.status != "failed-before-grant" and not run.snapshot.get("receipt_digest")):
                return None
            supported = True
        elif record.intent.side_effect:
            return None
    projected = {message.get("tool_call_id"): message for message in messages[latest + 1:]}
    if not supported or set(projected) != set(calls) or len(messages) - latest - 1 != len(calls):
        return None
    for call in calls:
        result = records[call].result
        if result is None or projected[call].get("content") != projectToolResult(result, call).get("content"):
            return None
    checkpoint = view.checkpoint
    if checkpoint is None:
        return None
    latest_input = next((item for item in reversed(checkpoint.accepted_inputs) if item.state == "consumed"), None)
    return (latest_input, turns) if latest_input is not None and latest_input.input_id == marker.get("input") else None
