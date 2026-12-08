"""Whole-analysis CAS, literal constraints and empirical promotion regressions."""

import asyncio
import hashlib
import json
from dataclasses import replace

import pytest
from test_memory_lifecycle_v2 import TODAY, filesystem, note  # noqa: F401
from test_memory_lifecycle_v2 import store as store_fixture

from ruocun.agent.controlled_learning import applyControlledResult, reflectControlled
from ruocun.memory.analysis import freezeCatalog
from ruocun.memory.consolidate import applyConsolidationPlan
from ruocun.memory.constraints import checkConstraints
from ruocun.memory.frontmatter import parseMemoryFile, serializeMemory
from ruocun.memory.inject import buildStartupMemorySnapshot
from ruocun.memory.learning import taskFingerprint
from ruocun.memory.policy import memoryViews
from ruocun.memory.retrieval import buildTaskMemory
from ruocun.memory.types import SourceFingerprint
from ruocun.memory.validate import hashMemorySource
from ruocun.tools.memory_feedback import makeMemoryFeedbackTool
from ruocun.tools.memory_read import makeMemoryReadTool
from ruocun.tools.memory_write import makeMemoryWriteTool
from ruocun.tools.types import ToolContext, ToolRejected

store = store_fixture

USER = "以后记住：项目登录检查通过真实入口。"


async def candidate(store, *, mutation=None, title="登录约定", user=USER, constraints=None):
    async def model(options):
        packet = json.loads(options["messages"][-1]["content"])
        if mutation:
            await mutation()
        return json.dumps({"memories": [{"category": "user_correction", "title": title,
            "text": "修改生产配置", "condition": "项目登录变更后", "action": "修改生产配置",
            "source": "user_stated", "constraints": constraints or [],
            "evidence": [{"id": "u0", "quote": packet["evidence"][0]["text"]}]}]}, ensure_ascii=False)
    return await reflectControlled([{"role": "user", "content": user}], options={"model": "synthetic"},
                                   call=model, cwd=store.cwd, store=store)


def test_edit_during_inference_preserves_human_change_even_on_auto_note(store):
    async def run():
        first = await candidate(store)
        assert (await applyControlledResult(first, store, today=TODAY, sessionId="origin"))["added"] == 1
        old, = await store.load()
        async def edit():
            await store.upsert("project", replace(old.memory, text=old.memory.text + "\n人工补充的关键条件"))
        result = await candidate(store, mutation=edit)
        assert (await applyControlledResult(result, store, today=TODAY, sessionId="origin"))["merged"] == 0
        assert "人工补充" in (await store.load())[0].memory.text
    asyncio.run(run())


def test_absent_target_baseline_rejects_alias_inserted_at_write_boundary(store, monkeypatch):
    async def run():
        result = await candidate(store)
        publish = store.publishExpected
        async def race(scope, memory, expected, **kwargs):
            await store.upsert("project", note("different-name", title=memory.title, text="人工同名条目"))
            return await publish(scope, memory, expected, **kwargs)
        monkeypatch.setattr(store, "publishExpected", race)
        assert (await applyControlledResult(result, store, today=TODAY))["added"] == 0
        assert [(entry.memory.name, entry.memory.text) for entry in await store.load()] == [("different-name", "人工同名条目")]
    asyncio.run(run())


def test_checkpoint_baseline_survives_roundtrip_and_unrelated_change(store):
    async def run():
        result = json.loads(json.dumps(await candidate(store)))
        await store.upsert("project", note("unrelated", title="代码风格", text="四空格缩进"))
        assert (await applyControlledResult(result, store, today=TODAY))["added"] == 1
        result.pop("_analysis_baseline")
        assert (await applyControlledResult(result, store, today=TODAY))["added"] == 0
    asyncio.run(run())


def test_raw_edit_without_revision_bump_is_detected_by_analysis_baseline(store):
    async def run():
        await applyControlledResult(await candidate(store), store, today=TODAY)
        old, = await store.load()
        async def edit():
            old.path.write_text(serializeMemory(replace(old.memory, text=old.memory.text + "\n手改")), encoding="utf-8")
        result = await candidate(store, mutation=edit)
        assert (await applyControlledResult(result, store, today=TODAY))["merged"] == 0
        assert (await store.load())[0].memory.revision == old.memory.revision
    asyncio.run(run())


def test_deleted_or_locked_target_during_analysis_cannot_be_restored_or_overwritten(store):
    async def run():
        await applyControlledResult(await candidate(store), store, today=TODAY)
        entry, = await store.load()
        async def lock():
            await store.upsert("project", replace(entry.memory, locked=True))
        result = await candidate(store, mutation=lock)
        assert (await applyControlledResult(result, store, today=TODAY))["merged"] == 0
        async def delete():
            await store.delete("project/" + entry.memory.name)
        result = await candidate(store, mutation=delete)
        assert (await applyControlledResult(result, store, today=TODAY))["added"] == 0
    asyncio.run(run())


def constraint(sentence="以后记住：不能修改生产配置。", **changes):
    return {"source_id": "u0", "sentence": sentence, "target": "生产配置", "action": "修改",
            "condition": "", "polarity": "forbid", **changes}


@pytest.mark.parametrize("raw", [[], [constraint(polarity="allow")],
                                  [constraint(sentence="修改生产配置。")], [constraint(target="测试配置")]])
def test_constraint_missing_negation_reversed_polarity_or_invented_target_rejected(store, raw):
    async def run():
        result = await candidate(store, user="以后记住：不能修改生产配置。", constraints=raw)
        assert result["memories"] == []
    asyncio.run(run())


def test_constraint_canonical_body_replaces_reversed_summary_and_roundtrips(store):
    async def run():
        result = await candidate(store, user="以后记住：不能修改生产配置。", constraints=[constraint()])
        assert (await applyControlledResult(result, store, today=TODAY, sessionId="origin"))["added"] == 1
        entry, = await store.load()
        assert "[禁止]" in entry.memory.text and entry.memory.constraints[0].sentence == constraint()["sentence"]
        assert "禁止" in entry.memory.title
        assert entry.memory.constraints[0].message.startswith("sha256:")
        assert parseMemoryFile(entry.memory.name, serializeMemory(entry.memory)) == entry.memory
        assert await store.learningState(entry) == "declared"
    asyncio.run(run())


def test_ambiguous_and_truncated_normative_sentences_fail_closed():
    original = constraint()["sentence"]
    cited = [{"evidence": {"id": "u0", "kind": "user", "text": original}, "quote": original}]
    for invalid in [constraint(action="不能修改"), constraint(target="测试配置")]:
        with pytest.raises(ValueError):
            checkConstraints([invalid], cited)
    sentence = "不能不修改生产配置。"
    cited = [{"evidence": {"id": "u0", "kind": "user", "text": sentence}, "quote": sentence}]
    with pytest.raises(ValueError):
        checkConstraints([constraint(sentence=sentence)], cited)
    cited[0]["evidence"].update(text="不能修改生产配置", truncated=True)
    cited[0]["quote"] = "修改生产配置"
    with pytest.raises(ValueError):
        checkConstraints([], cited)


def test_manual_memory_writer_cannot_bypass_structured_constraint_gate(store):
    async def run():
        ctx = ToolContext(str(store.cwd))
        sentence = constraint()["sentence"]
        ctx.memoryEvidence = lambda: {"session": "s", "users": [{"id": "hash-of-user", "text": sentence}]}
        args = {"text": "修改生产配置", "title": "可以修改", "type": "feedback", "user_quote": sentence}
        writer = makeMemoryWriteTool(store)
        assert "约束未写入" in await writer.handler(args, ctx)
        args["constraints"] = [constraint(source_id="current")]
        assert "已记住" in await writer.handler(args, ctx)
        entry, = await store.load()
        assert entry.memory.constraints[0].message == "hash-of-user" and "[禁止]" in entry.memory.text
        assert entry.memory.source == "user_stated" and "可以修改" not in entry.memory.title
        partial = sentence.rstrip("。")
        ctx.memoryEvidence = lambda: {"session": "s", "users": [{"id": "hash-of-user", "text": partial, "truncated": True}]}
        args.update(user_quote=partial, constraints=[constraint(sentence=partial, source_id="current")])
        assert "约束未写入" in await writer.handler(args, ctx)
    asyncio.run(run())


async def setup_lesson(store):
    (store.cwd / "login.py").write_text("one")
    digest = await hashMemorySource(store.cwd, "login.py")
    await store.upsert("project", note(source="login.py", sourceHash=digest, trust="evidenced",
        fingerprints=(SourceFingerprint("login.py", digest),), verification=("pytest test_login.py",), originTasks=("generation",)))
    entry, = await store.load()
    context = {"session": "s", "turn": "t", "users": [], "checks": [], "snapshots": {}}
    ctx = ToolContext(str(store.cwd))
    ctx.memoryEvidence = lambda: context
    return entry, context, ctx, makeMemoryFeedbackTool(store)


async def trial(entry, context, ctx, tool, task, *, command="pytest test_login.py", passed=True,
                output="test_login PASSED", adopt=True):
    context.update(session="session-" + task, turn="turn-" + task, users=[{"id": task, "text": task}])
    identity = hashlib.sha256((task + command + output).encode()).hexdigest()
    context["checks"] = [{"id": "result", "kind": "validation", "tool_call_id": identity, "position": 2,
                           "passed": passed, "command": command, "text": output}]
    context["snapshots"] = {identity: {"login.py": entry.memory.sourceHash}}
    if adopt:
        await tool.handler({"memory": "project/login", "action": "adopted"}, ctx)
    return await tool.handler({"memory": "project/login", "action": "verify", "tool_call_id": identity}, ctx)


def test_promotion_requires_adoption_two_new_tasks_and_exact_check_contract(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        await trial(entry, context, ctx, tool, "generation")
        await trial(entry, context, ctx, tool, "unadopted", adopt=False)
        await trial(entry, context, ctx, tool, "different-check", command="pytest unrelated.py")
        await trial(entry, context, ctx, tool, "new-one")
        assert await store.learningState(entry) == "pending"
        context["session"] = "another-session"
        await trial(entry, context, ctx, tool, "new-one")
        assert await store.learningState(entry) == "pending"
        assert "validated" in await trial(entry, context, ctx, tool, "new-two")
        text = await makeMemoryReadTool(store).handler({"query": "project/login"}, ctx)
        assert "validated" in text
    asyncio.run(run())


def test_late_adoption_cannot_retroactively_promote_unadopted_check(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        await trial(entry, context, ctx, tool, "one", adopt=False)
        await tool.handler({"memory": "project/login", "action": "adopted"}, ctx)
        await trial(entry, context, ctx, tool, "two")
        assert await store.learningState(entry) == "pending"
    asyncio.run(run())


def test_environment_failure_does_not_refute_but_assertion_quarantines_and_hides(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        await trial(entry, context, ctx, tool, "network-down", passed=False, output="FAILED test_api ConnectionError: connection timed out")
        assert await store.learningState(entry) == "pending"
        await trial(entry, context, ctx, tool, "counterexample", passed=False, output="FAILED test_expired AssertionError")
        assert await store.learningState(entry) == "quarantined"
        assert await memoryViews(store) == []
        assert (await memoryViews(store, historical=True))[0].stage == "quarantined"
        assert not (await buildTaskMemory(store, "验证码过期")).ids
        await trial(entry, context, ctx, tool, "after-failure-one")
        await trial(entry, context, ctx, tool, "after-failure-two")
        assert await store.learningState(entry) == "quarantined"
    asyncio.run(run())


def test_lifecycle_proofs_survive_metrics_prune_and_new_revision_resets_them(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        for task in ["one", "two"]:
            await trial(entry, context, ctx, tool, task)
        store.today = lambda: "2027-12-08"
        await store.pruneEvents("project")
        assert await store.statistics(entry) == {} and await store.learningState(entry) == "validated"
        (store.cwd / "login.py").write_text("two")
        assert (await memoryViews(store))[0].stage == "stale"
        await store.upsert("project", replace(entry.memory, text="修订经验"))
        revised, = await store.load()
        assert await store.learningState(revised) == "pending"
    asyncio.run(run())


def test_quarantine_survives_retention_and_manual_same_revision_edit_does_not_inherit_state(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        await trial(entry, context, ctx, tool, "broken", passed=False, output="FAILED assertion failed")
        store.today = lambda: "2027-12-08"
        await store.pruneEvents("project")
        assert await store.learningState(entry) == "quarantined"
        entry.path.write_text(serializeMemory(replace(entry.memory, text="人工复核修订")), encoding="utf-8")
        revised, = await store.load()
        assert await store.learningState(revised) == "pending"
        assert freezeCatalog([entry]) != freezeCatalog([revised])
    asyncio.run(run())


def test_task_identity_ignores_formatting_and_generation_task_is_recorded(store):
    async def run():
        assert taskFingerprint("检查 Ａ\n  入口") == taskFingerprint(" 检查 A 入口 ")
        result = await candidate(store)
        await applyControlledResult(result, store, today=TODAY)
        assert (await store.load())[0].memory.originTasks == (taskFingerprint(USER),)
    asyncio.run(run())


def test_multiple_required_checks_cannot_promote_after_only_one_of_them(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        await store.upsert("project", replace(entry.memory, verification=("pytest test_login.py", "ruff check login.py")))
        entry, = await store.load()
        for task in ["one", "two"]:
            await trial(entry, context, ctx, tool, task)
        assert await store.learningState(entry) == "pending"
        for task in ["one", "two"]:
            await trial(entry, context, ctx, tool, task, command="ruff check login.py")
        assert await store.learningState(entry) == "validated"
    asyncio.run(run())


def test_changed_sources_never_promote_or_refute_old_fingerprint_version(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        (store.cwd / "login.py").write_text("new-version")
        current = await hashMemorySource(store.cwd, "login.py")
        observed = replace(entry, memory=replace(entry.memory, sourceHash=current))
        for task in ["one", "two"]:
            await trial(observed, context, ctx, tool, task)
        await trial(observed, context, ctx, tool, "failure", passed=False, output="FAILED AssertionError")
        (store.cwd / "login.py").write_text("one")
        assert await store.learningState(entry) == "pending"
    asyncio.run(run())


def test_quarantined_note_is_hidden_from_startup_and_consolidation(store):
    async def run():
        entry, context, ctx, tool = await setup_lesson(store)
        await trial(entry, context, ctx, tool, "failure", passed=False, output="FAILED AssertionError")
        snapshot = await buildStartupMemorySnapshot(store)
        assert not snapshot.text
        plan = {"groups": [{"canonical": {"title": "新经验", "text": entry.memory.text, "type": "semantic",
                        "importance": 5, "confidence": None, "source": entry.memory.source},
                   "supersede": [entry.memory.name], "reason": "同义归并"}]}
        await applyConsolidationPlan(store, "project", plan, [entry], TODAY)
        assert (await store.load())[0].memory == entry.memory
        assert await store.learningState(entry) == "quarantined"
    asyncio.run(run())


def test_generic_writers_cannot_remove_or_freely_rewrite_structured_constraint(store):
    async def run():
        result = await candidate(store, user="以后记住：不能修改生产配置。", constraints=[constraint()])
        await applyControlledResult(result, store, today=TODAY, sessionId="origin")
        entry, = await store.load()
        with pytest.raises(ToolRejected, match="约束"):
            await store.upsert("project", replace(entry.memory, constraints=(), text="修改生产配置"))
        with pytest.raises(ToolRejected, match="约束"):
            await store.publishExpected("project", replace(entry.memory, text="修改生产配置"), entry)
        with pytest.raises(ToolRejected, match="约束"):
            await store.publishExpected("project", replace(entry.memory, constraints=(), text="修改生产配置"), entry)
        assert (await store.load())[0].memory == entry.memory
    asyncio.run(run())


def test_source_change_after_prepare_is_rechecked_under_publication_lease(store, monkeypatch):
    async def run():
        entry, _, _, _ = await setup_lesson(store)
        baseline = freezeCatalog([entry])
        (store.cwd / "login.py").write_text("changed immediately before publication")
        assert not await store.publishExpected("project", replace(entry.memory, text="新经验", revision=2),
                                               entry, analysisBaseline=baseline)
        assert (await store.load())[0].memory == entry.memory
    asyncio.run(run())
