"""Mandatory checks, parameter composition, operator grants and durable recovery."""

import asyncio
import json
import os
import shlex
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from ruocun.hooks.hooks import HookFileRef, HookRuntime, HookSpec, RunCtx, loadHooks
from ruocun.hooks.journal import HookBlocked, HookOutcomeUnknown, runJournaledHooks
from ruocun.hooks.policy import HookExecutionPolicy, HookNotAuthorized, grantHook
from ruocun.platform.process_tree import ForegroundResult
from ruocun.platform.sandbox import SandboxUnavailable
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.schema import objectSchema
from ruocun.tools.tool_batch import UnknownToolOutcome, executeToolBatch
from ruocun.tools.types import Tool, ToolContext

ARGS = {"path": "notes/preview.md", "content": "已核对"}


def output(value=None, *, code=0, aborted=False, capped=False):
    return ForegroundResult("" if value is None else json.dumps(value), "failed" if code else "",
                            code, aborted, 1, outputCapped=capped)


class Journal:
    def __init__(self):
        self.intents = {}
        self.results = {}
        self.order = []

    async def intent(self, key, name, args, effect):
        metadata = (name, args, effect)
        self.order.append(("intent", name))
        if key in self.intents:
            assert self.intents[key] == metadata
            if key not in self.results:
                raise RuntimeError("unresolved intent")
            return self.results[key]
        self.intents[key] = metadata
        return None

    async def result(self, key, text, image_data=None):
        self.order.append(("result", self.intents[key][0]))
        self.results[key] = text


@pytest.fixture
def unit_runtime(tmp_path, monkeypatch):
    # Boundary preparation is tested separately; these tests do not spawn a process.
    monkeypatch.setattr("ruocun.hooks.policy.sandboxExecutionPlan", lambda plan: plan)
    project = tmp_path / "project"
    project.mkdir()
    resource = project / "check.py"
    resource.write_text("print('original')")
    policy = HookExecutionPolicy(tmp_path / "operator/control/grants.json")

    def make(specs, results):
        for spec in specs:
            grantHook(policy, spec, project, [resource])
        runtime = HookRuntime(specs, {}, execution_policy=policy)
        seen = []

        async def command(spec, event, ctx, signal):
            seen.append(ctx)
            item = results[len(seen) - 1]
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(runtime, "_command", command)
        return runtime, RunCtx(str(project), "Write", json.dumps(ARGS),
                               payload={"tool": "Write", "args": json.dumps(ARGS)}), seen

    return make, policy, resource


@pytest.mark.parametrize("result", [output(aborted=True), output(capped=True), output(code=1),
                                   ForegroundResult('{"broken":', "", 0, False, 1)])
def test_required_failure_blocks_and_records_reason(unit_runtime, result):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", command="check", required=True),
                               HookSpec("PreToolUse", command="must-not-run")], [result])
    outcome = asyncio.run(runtime.run("PreToolUse", ctx, threading.Event()))
    assert outcome.block and outcome.permission_decision == "deny"
    assert outcome.failures[0]["policy"] == "block"
    assert len(seen) == 1


@pytest.mark.parametrize("policy,decision", [("block", "deny"), ("ask", "ask"), ("continue", None)])
def test_optional_failure_has_explicit_policy_and_visible_evidence(unit_runtime, policy, decision):
    make, _, _ = unit_runtime
    runtime, ctx, _ = make([HookSpec("PreToolUse", command="check", failure_policy=policy)], [output(code=1)])
    outcome = asyncio.run(runtime.run("PreToolUse", ctx, threading.Event()))
    assert outcome.permission_decision == decision
    assert outcome.failures and "Hook 失败" in outcome.additional_context


def test_required_cannot_be_silently_unsupported_or_cancelled(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", type="http", required=True)], [])
    assert asyncio.run(runtime.run("PreToolUse", ctx, threading.Event())).block
    assert not seen


@pytest.mark.parametrize("entry", [{"required": True, "failurePolicy": "continue"}, {"required": "yes"},
                                   {"timeout": -1}, {"timeout": True}, {"failurePolicy": "ignore"}])
def test_invalid_safety_configuration_fails_instead_of_disappearing(tmp_path, entry):
    file = tmp_path / "hooks.json"
    file.write_text(json.dumps({"PreToolUse": [{"command": "check", **entry}]}))
    with pytest.raises(ValueError):
        loadHooks([HookFileRef(file)])
    file.write_text("{broken")
    with pytest.raises(ValueError):
        loadHooks([HookFileRef(file)])


def test_patch_preserves_content_and_next_hook_receives_current_args(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", command="first"), HookSpec("PreToolUse", command="second")],
                              [output({"inputPatch": {"path": "reports/preview.md"}}),
                               output({"inputPatch": {"content": "第二次检查"}})])
    outcome = asyncio.run(runtime.run("PreToolUse", ctx, threading.Event()))
    assert not outcome.block
    assert outcome.updated_input == {"path": "reports/preview.md", "content": "第二次检查"}
    assert json.loads(seen[1].args_json)["path"] == "reports/preview.md"
    assert json.loads(seen[1].payload["args"])["content"] == ARGS["content"]
    assert [item["field"] for item in outcome.input_changes] == ["path", "content"]


def test_full_replacement_cannot_silently_drop_content(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, _ = make([HookSpec("PreToolUse", command="check")],
                           [output({"updatedInput": {"path": "reports/preview.md"}})])
    outcome = asyncio.run(runtime.run("PreToolUse", ctx, threading.Event()))
    assert outcome.block and "content" in outcome.reason and "inputPatch" in outcome.reason
    assert outcome.updated_input is None


@pytest.mark.parametrize("override", [False, True])
def test_conflicting_updates_need_explicit_override(unit_runtime, override):
    make, _, _ = unit_runtime
    runtime, ctx, _ = make([HookSpec("PreToolUse", command="first"),
                           HookSpec("PreToolUse", command="second", allow_input_override=override)],
                          [output({"inputPatch": {"path": "a.md"}}), output({"inputPatch": {"path": "b.md"}})])
    outcome = asyncio.run(runtime.run("PreToolUse", ctx, threading.Event()))
    assert outcome.block is not override
    assert outcome.updated_input["path"] == ("b.md" if override else "a.md")
    assert len(outcome.input_changes) == (2 if override else 1)


def test_denial_short_circuits_and_is_not_weakened_by_allow(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", command="deny"), HookSpec("PreToolUse", command="allow")],
                              [output({"hookSpecificOutput": {"permissionDecision": "deny"}})])
    outcome = asyncio.run(runtime.run("PreToolUse", ctx, threading.Event()))
    assert outcome.permission_decision == "deny" and len(seen) == 1


def test_success_receipt_is_reused_without_reexecuting_and_revocation_blocks(unit_runtime):
    make, policy, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", command="check")], [output()])
    journal = Journal()

    async def scenario():
        for _ in range(2):
            await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        assert len(seen) == 1
        policy.file.write_text('{"version":1,"grants":{}}')
        with pytest.raises(HookOutcomeUnknown):
            await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        assert len(seen) == 1
    asyncio.run(scenario())


def test_unknown_required_timeout_keeps_receipt_and_never_retries(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", command="check", required=True)], [output(aborted=True)])
    journal = Journal()

    async def scenario():
        for _ in range(2):
            with pytest.raises(HookOutcomeUnknown):
                await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        assert len(seen) == 1 and journal.results
    asyncio.run(scenario())


def test_reapproved_resource_cannot_reuse_an_old_check_receipt(unit_runtime):
    make, policy, resource = unit_runtime
    spec = HookSpec("PreToolUse", command="check")
    runtime, ctx, seen = make([spec], [output()])
    journal = Journal()

    async def scenario():
        await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        resource.write_text("new verifier")
        grantHook(policy, spec, Path(ctx.cwd), [resource])
        with pytest.raises(HookOutcomeUnknown):
            await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        assert len(seen) == 1
    asyncio.run(scenario())


def test_missing_or_corrupt_hook_receipt_does_not_repeat_process(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PreToolUse", command="check")], [output()])
    journal = Journal()

    async def scenario():
        await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        key = next(iter(journal.results))
        journal.results[key] = '{"outcome":"{}","digest":"wrong"}'
        with pytest.raises(HookOutcomeUnknown):
            await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        del journal.results[key]
        with pytest.raises(HookOutcomeUnknown):
            await runJournaledHooks(runtime, "PreToolUse", "call", ctx, threading.Event(), journal)
        assert len(seen) == 1
    asyncio.run(scenario())


def batch_fixture(runtime, ctx):
    writes, approvals, notices = [], [], []
    registry = ToolRegistry()

    async def write(args, tool_ctx):
        writes.append(args)
        file = Path(tool_ctx.workspaceRoot) / args["path"]
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(args["content"])
        return "written"

    registry.register(Tool("Write", "", objectSchema({"path": {"type": "string"},
                                                     "content": {"type": "string"}}, ["path", "content"]), "write", write))
    tool_ctx = ToolContext(ctx.cwd, toolHooks=runtime, notifyUser=notices.append)

    async def authorize(calls):
        approvals.extend(calls)
        return {call.call_id: json.loads(call.raw_args)["path"].startswith("notes/") for call in calls}

    async def execute(journal):
        return await executeToolBatch([("write-call", "Write", json.dumps(ARGS))], registry, tool_ctx,
                                      approve=None, journal=journal, authorize=None, authorize_batch=authorize,
                                      call_scope=None, permission_mode=None)
    return execute, writes, approvals, notices


def test_final_path_is_reauthorized_and_diff_is_visible(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, _ = make([HookSpec("PreToolUse", command="check")],
                           [output({"inputPatch": {"path": "reports/preview.md"},
                                    "hookSpecificOutput": {"permissionDecision": "allow"}})])
    execute, writes, approvals, notices = batch_fixture(runtime, ctx)
    outcome = asyncio.run(execute(Journal()))
    assert not writes and "拒绝" in outcome.messages[0]["content"]
    assert json.loads(approvals[0].raw_args)["path"] == "reports/preview.md"
    assert "notes/preview.md" in approvals[0].hook_note and "reports/preview.md" in notices[0]


def test_declared_deletion_still_fails_tool_schema_before_approval(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, _ = make([HookSpec("PreToolUse", command="check")], [output({"removeInputFields": ["content"]})])
    execute, writes, approvals, _ = batch_fixture(runtime, ctx)
    outcome = asyncio.run(execute(Journal()))
    assert "content" in outcome.messages[0]["content"] and not writes and not approvals


def test_required_post_failure_preserves_write_and_stops_without_second_write(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PostToolUse", command="check", required=True)], [output(code=1)])
    execute, writes, _, _ = batch_fixture(runtime, ctx)
    journal = Journal()
    with pytest.raises(UnknownToolOutcome, match="已保存的工具结果仍然有效"):
        asyncio.run(execute(journal))
    assert journal.results["write-call"] == "written"
    assert (Path(ctx.cwd) / ARGS["path"]).read_text() == ARGS["content"]
    assert journal.order.index(("result", "Write")) < journal.order.index(("intent", "PostToolUse:Write"))
    # Neither direct Hook recovery nor a cached tool can hide the failed Post.
    with pytest.raises(UnknownToolOutcome):
        asyncio.run(execute(journal))
    with pytest.raises(HookBlocked):
        asyncio.run(runJournaledHooks(runtime, "PostToolUse", "write-call", ctx, threading.Event(), journal))
    assert len(writes) == len(seen) == 1


def test_unapproved_post_is_rejected_before_write(unit_runtime):
    make, policy, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PostToolUse", command="check", required=True)], [])
    policy.file.unlink()
    execute, writes, _, _ = batch_fixture(runtime, ctx)
    outcome = asyncio.run(execute(Journal()))
    assert not writes and not seen and "准入失败" in outcome.messages[0]["content"]


def test_successful_post_and_tool_are_both_reused_without_execution(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, seen = make([HookSpec("PostToolUse", command="check", required=True)], [output()])
    execute, writes, _, _ = batch_fixture(runtime, ctx)
    journal = Journal()
    first = asyncio.run(execute(journal))
    second = asyncio.run(execute(journal))
    assert first.messages == second.messages
    assert len(writes) == len(seen) == 1


def test_session_start_required_failure_prevents_continuation(unit_runtime):
    make, _, _ = unit_runtime
    runtime, ctx, _ = make([HookSpec("SessionStart", command="check", required=True)], [output(code=1)])
    with pytest.raises(HookBlocked):
        asyncio.run(runJournaledHooks(runtime, "SessionStart", "start", ctx, threading.Event(), Journal()))


def test_unapproved_hook_never_spawns_even_when_optional(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    marker = workspace / "unexpected"
    runtime = HookRuntime([HookSpec("PreToolUse", command=f"touch {shlex.quote(str(marker))}")], {})
    outcome = asyncio.run(runtime.run("PreToolUse", RunCtx(str(workspace)), threading.Event()))
    assert outcome.block and not marker.exists()


def test_operator_grant_is_bound_to_workspace_spec_and_resource_version(tmp_path, monkeypatch):
    monkeypatch.setattr("ruocun.hooks.policy.sandboxExecutionPlan", lambda plan: plan)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = workspace / "check.py"
    script.write_text("original")
    spec = HookSpec("PreToolUse", command="python check.py", required=True)
    policy = HookExecutionPolicy(tmp_path / "operator/grants.json")
    grantHook(policy, spec, workspace, [script])
    policy.validate_required([spec], workspace)
    for edited in ([], [replace(spec, required=False)]):
        with pytest.raises(HookNotAuthorized, match="强制 Hook"):
            policy.validate_required(edited, workspace)
    ctx = RunCtx(str(workspace))
    policy.prepare(spec, ctx, {})
    with pytest.raises(HookNotAuthorized):
        policy.prepare(replace(spec, required=False), ctx, {})
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(HookNotAuthorized):
        policy.prepare(spec, RunCtx(str(other)), {})
    script.write_text("changed")
    with pytest.raises(HookNotAuthorized, match="版本已变化"):
        policy.prepare(spec, ctx, {})
    with pytest.raises(ValueError, match="工作区外"):
        grantHook(HookExecutionPolicy(workspace / "grant.json"), spec, workspace, [script])


def test_minimal_environment_and_sandbox_are_applied(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = workspace / "check.py"
    script.write_text("pass")
    spec = HookSpec("PreToolUse", command="check")
    policy = HookExecutionPolicy(tmp_path / "operator/grants.json")
    grantHook(policy, spec, workspace, [script], env_allow=["BUILD_MODE"])
    seen = []
    monkeypatch.setattr("ruocun.hooks.policy.sandboxExecutionPlan", lambda plan: seen.append(plan) or plan)
    env = dict(policy.prepare(spec, RunCtx(str(workspace)), {"OPENAI_API_KEY": "secret", "PATH": ".",
                                                          "PYTHONPATH": ".", "BUILD_MODE": "test"}).environment)
    assert "OPENAI_API_KEY" not in env and "PYTHONPATH" not in env and env["PATH"] != "."
    assert env["BUILD_MODE"] == "test" and env["RUOCUN_SANDBOX"] == env["RUOCUN_SANDBOX_NO_NET"] == "1"
    assert seen and seen[0].cwd == str(workspace)
    with pytest.raises(ValueError):
        grantHook(policy, spec, workspace, [script], env_allow=["BASH_ENV"])
    monkeypatch.setattr("ruocun.hooks.policy.sandboxExecutionPlan", lambda plan: (_ for _ in ()).throw(SandboxUnavailable("no backend")))
    required = replace(spec, required=True)
    grantHook(policy, required, workspace, [script])
    runtime = HookRuntime([required], {}, execution_policy=policy)
    outcome = asyncio.run(runtime.run("PreToolUse", RunCtx(str(workspace)), threading.Event()))
    assert outcome.block and "no backend" in outcome.reason


@pytest.mark.skipif(os.name == "nt", reason="POSIX process fixture; Windows requires native shell verification")
def test_real_process_receives_stdin_without_inheriting_credentials(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = workspace / "check.py"
    script.write_text("import json,sys,os\np=json.load(sys.stdin)\nassert 'OPENAI_API_KEY' not in os.environ\n"
                      "print(json.dumps({'inputPatch':{'path':'reports/'+p['tool']+'.md'}}))\n")
    spec = HookSpec("PreToolUse", command=f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}", required=True)
    policy = HookExecutionPolicy(tmp_path / "operator/grants.json")
    # Explicit host grant solely for this local fixture; production defaults remain sandboxed.
    grantHook(policy, spec, workspace, [script], sandbox=False, no_network=False)
    runtime = HookRuntime([spec], {"OPENAI_API_KEY": "synthetic-secret"}, execution_policy=policy)
    outcome = asyncio.run(runtime.run("PreToolUse", RunCtx(str(workspace), "Write", json.dumps(ARGS),
                                                          payload={"tool": "Write", "args": json.dumps(ARGS)}), threading.Event()))
    assert not outcome.block and outcome.updated_input == {**ARGS, "path": "reports/Write.md"}


@pytest.mark.skipif(sys.platform != "darwin", reason="Native macOS Seatbelt boundary verification")
def test_native_sandbox_blocks_outside_write_and_network():
    scratch = Path(__file__).resolve().parents[1] / ".scratch"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hook-seatbelt-", dir=scratch) as folder:
        base = Path(folder)
        workspace = base / "workspace"
        workspace.mkdir()
        outside = base / "outside.txt"
        script = workspace / "check.pl"
        script.write_text(
            "use strict; use Socket;\n"
            "open(my $f, '>', 'inside.txt') or die $!; print $f 'allowed'; close($f);\n"
            f"if (open(my $o, '>', {str(outside)!r})) {{ die 'outside write allowed'; }}\n"
            "die 'outside write not denied' unless $! == 1 || $! == 13;\n"
            "socket(my $s, PF_INET, SOCK_STREAM, 0) or die $!;\n"
            "connect($s, sockaddr_in(9, inet_aton('127.0.0.1'))) and die 'network allowed';\n"
            "die 'network not denied' unless $! == 1 || $! == 13;\n"
            "die 'missing protocol field' unless $ENV{RUOCUN_HOOK_EVENT} eq 'PreToolUse';\n"
            "die 'missing grant env' unless $ENV{SYNTHETIC_VISIBLE} eq 'allowed';\n"
            "die 'inherited unapproved env' if exists $ENV{SYNTHETIC_HIDDEN};\n"
            "print 'sandbox verified';\n")
        spec = HookSpec("PreToolUse", command=f"/usr/bin/perl {shlex.quote(str(script))}", required=True)
        policy = HookExecutionPolicy(base / "operator/grants.json")
        grantHook(policy, spec, workspace, [script], env_allow=["SYNTHETIC_VISIBLE"])
        runtime = HookRuntime([spec], {"SYNTHETIC_VISIBLE": "allowed", "SYNTHETIC_HIDDEN": "hidden"},
                              execution_policy=policy)
        outcome = asyncio.run(runtime.run("PreToolUse", RunCtx(str(workspace)), threading.Event()))
        assert not outcome.block, outcome.reason
        assert "sandbox verified" in outcome.additional_context
        assert (workspace / "inside.txt").exists() and not outside.exists()
