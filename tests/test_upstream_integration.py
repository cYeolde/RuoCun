"""Cross-version behavior, with an explicit POSIX file adapter (not Windows ACL acceptance)."""
import asyncio
import hashlib
import json
import subprocess
from dataclasses import replace

import pytest
from test_experience_learning_v2 import candidate, setup_lesson, trial
from test_memory_lifecycle_v2 import TODAY, filesystem  # noqa: F401
from test_memory_lifecycle_v2 import store as store_fixture

from ruocun.agent.controlled_learning import applyControlledResult
from ruocun.memory.engineering_provenance import stamp
from ruocun.memory.inject import buildStartupMemorySnapshot
from ruocun.memory.policy import memoryViews
from ruocun.memory.project_projection import mark_memory, workspace_view
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.retrieval import buildMemoryChecks, buildTaskMemory
from ruocun.memory.types import EvidenceRef
from ruocun.skills.evolution import EvolutionStore
from ruocun.tools.memory_read import makeMemoryReadTool
from ruocun.tools.types import ToolContext, ToolRejected

store = store_fixture


@pytest.mark.parametrize("action", ["forget", "correct"])
def test_engineering_mutation_during_analysis_cannot_create_unbound_experience(store, action):
    async def run():
        project = ProjectMemory(store.userRoot, store.cwd)
        project.enable()
        identity = project.capture("以后记住：项目登录检查通过真实入口。", kind="rule", source="user_stated", source_id="s/main/r1")
        async def mutate():
            if action == "forget":
                assert project.forget(identity)
            else:
                assert project.correct(identity, "以后使用新的项目约定")
        result = await candidate(store, mutation=mutate)
        assert (await applyControlledResult(result, store, today=TODAY, sessionId="s"))["added"] == 0
        assert not await store.load()
    asyncio.run(run())


def test_withdrawal_reaches_hybrid_recall_request_projection_and_skill_gate(store):
    async def run():
        entry, context, ctx, feedback = await setup_lesson(store)
        project = ProjectMemory(store.userRoot, store.cwd)
        project.enable()
        identity = project.capture("pytest test_login.py", kind="verified", source_id="s/main/r2")
        row = project.get(identity)
        proof = EvidenceRef("s", identity, str(row.version), "engineering", stamp(row))
        await store.upsert("project", replace(entry.memory, evidence=(*entry.memory.evidence, proof)))
        entry, = await store.load()
        await trial(entry, context, ctx, feedback, "one")
        await trial(entry, context, ctx, feedback, "two")
        evolution = EvolutionStore(store, allowSynthetic=True)
        assert await evolution.sourceValid(evolution.source(entry))
        body = mark_memory("project/login", entry.contentDigest, "CERTIFIED-EXPERIENCE")
        messages = [{"role": "system", "content": body}]
        assert "CERTIFIED-EXPERIENCE" in str(workspace_view(store, project, messages))
        assert project.forget(identity)
        assert not await memoryViews(store)
        assert "CERTIFIED-EXPERIENCE" not in str(workspace_view(store, project, messages))
        assert not await evolution.sourceValid(evolution.source(entry))
        with pytest.raises(ToolRejected):
            await evolution.propose(entry)
        assert "project/login" not in (await buildMemoryChecks(store, "验证码登录", startup=await buildStartupMemorySnapshot(store), project=project)).ids
        assert "未找到" in await makeMemoryReadTool(store, project).handler({"query": "project/login"}, ctx)
    asyncio.run(run())


def test_hybrid_search_and_projection_exclude_quarantined_markdown(store):
    async def run():
        entry, context, ctx, feedback = await setup_lesson(store)
        project = ProjectMemory(store.userRoot, store.cwd)
        project.enable()
        await trial(entry, context, ctx, feedback, "counterexample", passed=False, output="FAILED AssertionError")
        assert await store.learningState(entry) == "quarantined"
        result = await buildMemoryChecks(store, "验证码过期登录", startup=await buildStartupMemorySnapshot(store), project=project)
        assert "project/login" not in result.ids
        body = mark_memory("project/login", entry.contentDigest, "QUARANTINED")
        assert "QUARANTINED" not in str(workspace_view(store, project, [{"role": "system", "content": body}]))
    asyncio.run(run())


def test_active_project_mode_keeps_structured_constraints_and_markdown_lifecycle(store):
    async def run():
        project = ProjectMemory(store.userRoot, store.cwd)
        project.enable()
        assert (await applyControlledResult(await candidate(store), store, today=TODAY, sessionId="s"))["added"] == 1
        row, = await store.load()
        result = await makeMemoryReadTool(store, project).handler({"query": "project/" + row.memory.name}, ToolContext(str(store.cwd)))
        assert "rev=" in result and "经验" not in (await buildStartupMemorySnapshot(store, maxTokens=0, project=project)).text
        assert "[[ruocun-memory" in result
    asyncio.run(run())


def test_nested_git_workspace_preserves_native_source_scope_and_receipt_versions(store):
    from ruocun.agent.project_learning import capture_project_turn
    from ruocun.memory.engineering_provenance import dependencies, freeze
    from ruocun.session.archive import digest

    subprocess.run(["git", "init", "-q", str(store.cwd)], check=True)
    nested = store.cwd / "package"
    nested.mkdir()
    (nested / "price.py").write_text("price = 180\n")
    project = ProjectMemory(store.userRoot, nested)
    project.enable()
    def call(identity, name, args):
        return {"role": "assistant", "tool_calls": [{"id": identity, "type": "function", "function": {
            "name": name, "arguments": json.dumps(args)}}]}
    messages = [{"role": "user", "content": "修复项目价格测试"},
        call("failed", "Bash", {"command": "pytest test_price.py"}),
        {"role": "tool", "tool_call_id": "failed", "content": "FAILED AssertionError\n[exit 1,运行 0s]"},
        call("edit", "Edit", {"path": "price.py", "old_string": "200", "new_string": "180"}),
        {"role": "tool", "tool_call_id": "edit", "content": "已编辑 price.py"},
        call("passed", "Bash", {"command": "pytest test_price.py"}),
        {"role": "tool", "tool_call_id": "passed", "content": "1 passed\n[exit 0,运行 0s]"}]
    fingerprint = hashlib.sha256((nested / "price.py").read_bytes()).hexdigest()[:16]
    prefix = digest(["s", "main"])[:16]
    lineage = [f"{prefix}-r{i+1}v1" for i in range(len(messages))]
    result = capture_project_turn(project, messages, session_id="s", lineage=lineage,
        original_user=messages[0]["content"], source_snapshots={
            "edit:edit": {"package/price.py": fingerprint}, "passed": {"package/price.py": fingerprint}})
    assert result["added"] == 2
    row = next(row for row in project.visible() if row.kind == "verified")
    assert row.source == "price.py" and row.source_status() == "来源一致"
    record = {"memory": {"source": "package/price.py"}, "citations": [{
        "evidence": {"id": "t6", "kind": "validation", "command": "pytest test_price.py"}, "quote": "1 passed"}]}
    assert any(ref["id"] == row.id for ref in dependencies(record, freeze(project), nested))

    old = project.capture("pytest test_price.py", kind="verified", source="price.py", source_hash=fingerprint,
                          source_id="older-session/main/old")
    assert project.forget(old)
    refs = dependencies(record, freeze(project), nested, {"t6": row.source_id})
    assert [ref["id"] for ref in refs] == [row.id]
    assert asyncio.run(buildTaskMemory(store, "pytest price", project=project, maxTokens=0)).text == ""
