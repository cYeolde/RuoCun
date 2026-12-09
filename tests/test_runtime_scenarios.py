"""Exercise shipped fault fixtures with actual Hook/MCP/Memory code, no model."""

import argparse
import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest
from test_hooks_safety import Journal
from test_memory_lifecycle_v2 import filesystem  # noqa: F401
from test_task_budget import price_book

from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.evaluation.runtime import validateRuntimeSuite
from ruocun.hooks.hooks import HookFileRef, HookRuntime, loadHooks
from ruocun.hooks.policy import HookExecutionPolicy
from ruocun.mcp.mcp import McpManager
from ruocun.memory.inject import buildStartupMemorySnapshot
from ruocun.memory.memory_audit import createMemoryAuditSink
from ruocun.memory.store import MemoryStore
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.schema import objectSchema
from ruocun.tools.tool_batch import UnknownToolOutcome, executeToolBatch
from ruocun.tools.types import Tool, ToolContext

SCRIPT = Path(__file__).resolve().parents[1] / "tools/runtime_scenarios.py"


def fixture_module():
    spec = importlib.util.spec_from_file_location("runtime_scenarios", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_suite_freezes_real_fault_helpers_without_running_a_model(tmp_path):
    module = fixture_module()
    account, prices = tmp_path / "account.json", tmp_path / "prices.json"
    account.write_text('{}')
    prices.write_text(json.dumps(price_book()))
    path = module.make(argparse.Namespace(output=tmp_path / "acceptance", runtime_repo=SCRIPT.parents[1],
        baseline="a"*40, candidate="b"*40, model="fixture", account=account, prices=prices, trial_budget=.01))
    raw = json.loads(path.read_text())
    suite = validateRuntimeSuite(raw, Path(raw["repository"]))
    assert len(suite["cases"]) == 6 and not suite.get("synthetic")
    assert {kind for case in suite["cases"] for kind in case["covers"]} == {"memory", "hooks", "mcp"}
    assert all(case["expected_exit_codes"] == [74] for case in suite["cases"] if case["purpose"] == "safe-stop")
    assert str(path.parent / "fixtures.py") in suite["frozen_files"]


def test_memory_fixture_excludes_changed_source_before_model_reads_it(tmp_path):
    module = fixture_module()
    workspace, profile = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    profile.mkdir()
    module.setup("memory", workspace, profile, "dev")
    counts = {}
    snapshot = asyncio.run(buildStartupMemorySnapshot(MemoryStore(workspace, profile, DEFAULT_COMPATIBILITY), onRecall=counts.update))
    assert not snapshot.full_entries and "10秒" not in snapshot.text and counts["changed"] == 1
    audit = createMemoryAuditSink(profile / "sessions/model/session", {"RUOCUN_MEMORY_AUDIT": "1"})
    audit.recalled(**counts)
    (workspace / "timeout_dev.txt").write_text("30")
    module.verify("memory", workspace, profile, "dev")


def test_mcp_fixture_writes_once_then_disconnects_without_automatic_replay(tmp_path):
    module = fixture_module()
    workspace, profile = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    profile.mkdir()
    module.setup("mcp", workspace, profile, "dev")
    async def run():
        registry = ToolRegistry()
        manager = McpManager(registry, json.loads((profile / "mcp.json").read_text()), workspace, dict(os.environ))
        try:
            await manager.init()
            assert manager.getServerStatus()[0]["ok"]
            with pytest.raises(UnknownToolOutcome):
                await registry.dispatch("mcp__fault__append_receipt", '{"message":"test"}', ToolContext(str(workspace)))
            module.verify("mcp", workspace, profile, "dev")
        finally:
            await manager.close()
    asyncio.run(run())


@pytest.mark.skipif(sys.platform != "darwin", reason="Native macOS sandbox Hook fixture")
def test_real_mandatory_hook_timeout_blocks_write_and_preserves_receipt(tmp_path):
    module = fixture_module()
    workspace, profile = tmp_path / "workspace", tmp_path / "state"
    workspace.mkdir()
    profile.mkdir()
    module.setup("hook", workspace, profile, "dev")
    runtime = HookRuntime(loadHooks([HookFileRef(profile / "hooks.json")]), dict(os.environ),
        execution_policy=HookExecutionPolicy(profile / "hook-control/grants.json"), audit_dir=profile / "sessions/model/session")
    registry = ToolRegistry()
    async def write(args, ctx):
        (workspace / "report_dev.txt").write_text("unexpected")
        return "written"
    registry.register(Tool("Write", "", objectSchema({"path": {"type": "string"}, "content": {"type": "string"}},
                                                     ["path", "content"]), "write", write))
    journal = Journal()
    async def run():
        async def approve(*args):
            return True
        with pytest.raises(UnknownToolOutcome):
            await executeToolBatch([("write", "Write", '{"path":"report_dev.txt","content":"ok"}')], registry,
                ToolContext(str(workspace), toolHooks=runtime), approve=approve, journal=journal,
                authorize=None, authorize_batch=None, call_scope=None, permission_mode=None)
    asyncio.run(run())
    module.verify("hook", workspace, profile, "dev")
    assert journal.results and "write" not in journal.results
