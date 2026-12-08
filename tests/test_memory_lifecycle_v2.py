"""Memory lifecycle regression tests; POSIX tests substitute only Windows file durability."""

import asyncio
import json
import multiprocessing
import os
import sqlite3
import subprocess
import tempfile
from contextlib import nullcontext
from dataclasses import replace

import pytest

from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.memory.budget import memoryTokens
from ruocun.memory.consolidate import applyConsolidationPlan
from ruocun.memory.context_view import (
    memoryRewrite,
    refreshMemoryContext,
    refreshMemoryView,
)
from ruocun.memory.frontmatter import parseMemoryFile, serializeMemory
from ruocun.memory.identity import projectId, projectRoot
from ruocun.memory.inject import buildStartupMemorySnapshot
from ruocun.memory.policy import memoryViews
from ruocun.memory.provenance import referencedSessions
from ruocun.memory.retrieval import buildTaskMemory
from ruocun.memory.store import MemoryStore
from ruocun.memory.types import EvidenceRef, SourceFingerprint, newMemory
from ruocun.memory.validate import hashMemorySource, validateMemory
from ruocun.tools.memory_feedback import makeMemoryFeedbackTool
from ruocun.tools.memory_read import makeMemoryReadTool
from ruocun.tools.memory_write import makeMemoryWriteTool
from ruocun.tools.types import ToolContext, ToolRejected

TODAY = "2026-12-06"


@pytest.fixture(autouse=True)
def filesystem(monkeypatch):
    if os.name == "nt":
        return
    from ruocun.memory import coordination, store

    def mkdir(path):
        path.mkdir(parents=True, exist_ok=True)

    def publish(path, data):
        mkdir(path.parent)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(descriptor, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)

    monkeypatch.setattr(store, "atomic_publish", publish)
    monkeypatch.setattr(store, "PrivateDirectory", lambda *a, **k: nullcontext())
    monkeypatch.setattr(store, "sync_directory", lambda path: None)
    monkeypatch.setattr(coordination, "ensure_private_dir", mkdir)
    monkeypatch.setattr(coordination, "PrivateDirectory", lambda *a, **k: nullcontext())


@pytest.fixture
def store(tmp_path):
    cwd = tmp_path / "repo"
    cwd.mkdir()
    return MemoryStore(cwd, tmp_path / "user", DEFAULT_COMPATIBILITY, today=lambda: TODAY)


def note(name="login", text="验证码过期必须通过真实登录入口检查", **changes):
    return replace(newMemory(name=name, text=text, type="semantic", today=TODAY), **changes)


def test_same_named_projects_and_worktrees_have_correct_identity(tmp_path):
    left, right = tmp_path / "a" / "repo", tmp_path / "b" / "repo"
    left.mkdir(parents=True)
    right.mkdir(parents=True)
    assert projectId(left) != projectId(right)
    subprocess.run(["git", "init", "-q", str(left)], check=True)
    private = left / ".git" / "worktrees" / "peer"
    private.mkdir(parents=True)
    (private / "commondir").write_text("../..")
    peer = tmp_path / "peer"
    peer.mkdir()
    (peer / ".git").write_text(f"gitdir: {private}")
    child = left / "nested"
    child.mkdir()
    assert projectRoot(peer) == projectRoot(child) == left
    assert projectId(peer) == projectId(child) == projectId(left)


def test_roundtrip_preserves_provenance_conditions_and_revision():
    item = note(applicability="验证码过期", trust="evidenced", revision=3,
                evidence=(EvidenceRef("session", "sha256:message", "check", "validation"),),
                fingerprints=(SourceFingerprint("login.py", "123"),), parents=("old",))
    assert parseMemoryFile(item.name, serializeMemory(item)) == item


def test_scope_collision_does_not_copy_metadata_or_increment_success(store):
    async def run():
        await store.upsert("user", note(source="user_stated", trust="explicit"))
        await store.upsert("project", note(text="项目特例", source="login.py", sourceHash="new"))
        await store.upsert("project", note(text="再次修改", source="new.py", sourceHash="latest"))
        entries = await store.load()
        user = next(entry.memory for entry in entries if entry.scope == "user")
        project = next(entry.memory for entry in entries if entry.scope == "project")
        assert user.text != project.text and user.revision == 1
        assert (project.source, project.sourceHash, project.uses, project.revision) == ("new.py", "latest", 0, 2)
    asyncio.run(run())


def test_every_read_path_excludes_expired_and_foreign_knowledge(store):
    async def run():
        await store.upsert("project", note(validUntil="2026-12-01"))
        await store.upsert("knowledge", note(name="foreign"))
        entry = (await store.loadNative("knowledge"))[0]
        entry.path.write_text(serializeMemory(replace(entry.memory, origin="another-repo")))
        assert await memoryViews(store) == []
        ctx = ToolContext(str(store.cwd))
        assert "未找到" in await makeMemoryReadTool(store).handler({"query": "login"}, ctx)
        historical = await makeMemoryReadTool(store).handler({"query": "login", "historical": True}, ctx)
        assert "stale" in historical
        assert not (await buildTaskMemory(store, "验证码过期")).ids
        assert not (await buildStartupMemorySnapshot(store)).text
    asyncio.run(run())


def test_unknown_and_changed_sources_are_not_reported_as_verified(store):
    async def run():
        assert await validateMemory(note(), store.cwd, TODAY) == "unchecked"
        assert await validateMemory(note(source="../outside"), store.cwd, TODAY) == "unsupported"
        assert await validateMemory(note(source="https://example.org/reference"), store.cwd, TODAY) == "unsupported"
        (store.cwd / "login.py").write_text("one")
        digest = await hashMemorySource(store.cwd, "login.py")
        item = note(fingerprints=(SourceFingerprint("login.py", digest),))
        assert await validateMemory(item, store.cwd, TODAY) == "ok"
        (store.cwd / "login.py").write_text("two")
        assert await validateMemory(item, store.cwd, TODAY) == "changed"
    asyncio.run(run())


def test_startup_budget_cannot_be_bypassed_by_locked_or_long_preferences(store):
    async def run():
        for index in range(4):
            await store.upsert("project", note(str(index), "长" * 3000, locked=True))
        snapshot = await buildStartupMemorySnapshot(store, maxTokens=600, fullTextTokens=300)
        assert memoryTokens(snapshot.text) <= 600
        assert not snapshot.full_entries and snapshot.index_entries
    asyncio.run(run())


def test_task_retrieval_reads_new_body_even_when_startup_had_same_name(store):
    async def run():
        await store.upsert("project", note(type="feedback", trust="explicit"))
        startup = await buildStartupMemorySnapshot(store)
        assert startup.full_entries
        await store.upsert("project", note(text="验证码过期需要检查新的路由", type="feedback", trust="explicit"))
        task = await buildTaskMemory(store, "验证码过期", startup=startup)
        assert "新的路由" in task.text and "同版本正文" not in task.text
    asyncio.run(run())


def test_global_preferences_require_current_explicit_quote(store):
    async def run():
        ctx = ToolContext(str(store.cwd))
        write = makeMemoryWriteTool(store)
        denied = await write.handler({"scope": "user", "type": "user", "text": "总是中文"}, ctx)
        assert "未写入全局" in denied and not await store.load()
        quote = "以后所有项目都用中文交流"
        ctx.memoryEvidence = lambda: {"session": "s", "turn": "t", "users": [{"id": "u1", "text": quote}]}
        await write.handler({"scope": "user", "type": "user", "text": "用中文交流", "user_quote": quote}, ctx)
        entry, = await store.load()
        assert entry.scope == "user" and entry.memory.trust == "explicit"
        await write.handler({"title": "项目测试", "type": "feedback", "text": "用 pytest"}, ctx)
        assert any(entry.scope == "project" for entry in await store.load())
    asyncio.run(run())


def test_empty_scoped_delete_cannot_match_the_fallback_memory_name(store):
    async def run():
        await store.upsert("project", note("mem"))
        result = await makeMemoryWriteTool(store).handler({"delete": True, "scope": "project"}, ToolContext(str(store.cwd)))
        assert "删除失败" in result and len(await store.load()) == 1
    asyncio.run(run())


def test_forget_removes_derived_notes_and_blocks_old_extraction(store):
    async def run():
        await store.upsert("project", note())
        await store.upsert("project", note("summary", "归并后的验证码经验", parents=("login",)))
        removed = await store.delete("login")
        assert set(removed.removed) == {"login", "summary"}
        assert not await store.load()
        with pytest.raises(ToolRejected, match="忘记"):
            await store.upsert("project", note())
        with pytest.raises(ToolRejected, match="忘记"):
            await store.publishExpected("project", note("renamed"), None)
        await store.upsert("project", note(), rememberAgain=True)
        assert len(await store.load()) == 1
    asyncio.run(run())


def test_recall_adoption_and_verification_counts_are_separate_and_idempotent(store):
    async def run():
        (store.cwd / "login.py").write_text("one")
        digest = await hashMemorySource(store.cwd, "login.py")
        await store.upsert("project", note(source="login.py", sourceHash=digest))
        entry, = await store.load()
        ctx = ToolContext(str(store.cwd))
        context = {"session": "s", "turn": "t", "checks": [], "snapshots": {}}
        ctx.memoryEvidence = lambda: context
        feedback = makeMemoryFeedbackTool(store)
        for _ in range(2):
            await store.recordEvent(entry, "recalled", session="s", reference="t")
            await feedback.handler({"memory": "project/login", "action": "adopted"}, ctx)
        assert await store.statistics(entry) == {"recalled": 1, "adopted": 1}
        assert "unverified" in await feedback.handler({"memory": "project/login", "action": "verify",
                                                       "tool_call_id": "check"}, ctx)
        context["checks"] = [{"kind": "validation", "tool_call_id": "check", "position": 2,
                              "passed": True, "command": "pytest test_login.py", "id": "t2"}]
        context["snapshots"] = {"check": {"login.py": digest}}
        assert "passed" in await feedback.handler({"memory": "project/login", "action": "verify",
                                                   "tool_call_id": "check"}, ctx)
        (store.cwd / "login.py").write_text("two")
        assert "unverified" in await feedback.handler({"memory": "project/login", "action": "verify",
                                                       "tool_call_id": "check"}, ctx)
        stats = await store.statistics(entry)
        assert stats["passed"] == 1 and (await store.load())[0].memory.confidence is None
    asyncio.run(run())


def test_stale_snapshot_cannot_overwrite_new_revision(store):
    async def run():
        await store.upsert("project", note())
        old, = await store.load()
        await store.upsert("project", note(text="新的用户要求"))
        assert not await store.publishExpected("project", replace(old.memory, text="旧候选"), old)
        assert (await store.load())[0].memory.text == "新的用户要求"
    asyncio.run(run())


def test_forget_blocks_paraphrases_from_same_evidence(store):
    async def run():
        proof = (EvidenceRef("original-session", "user-message-digest"),)
        await store.upsert("project", note(evidence=proof))
        await store.delete("project/login")
        with pytest.raises(ToolRejected, match="忘记"):
            await store.upsert("project", note("different-name", "完全改写的表达", evidence=proof))
    asyncio.run(run())


def test_expired_project_override_does_not_hide_global_preference(store):
    async def run():
        await store.upsert("user", note(type="user", trust="explicit"))
        await store.upsert("project", note(type="feedback", trust="explicit", validUntil="2026-12-01"))
        views = await memoryViews(store)
        assert len(views) == 1 and views[0].entry.scope == "user"
    asyncio.run(run())


def test_knowledge_owner_collision_can_be_updated_without_touching_other_project(store, tmp_path):
    async def run():
        peer_root = tmp_path / "peer"
        peer_root.mkdir()
        peer = MemoryStore(peer_root, store.userRoot, DEFAULT_COMPATIBILITY, today=lambda: TODAY)
        await store.upsert("knowledge", note())
        await peer.upsert("knowledge", note(text="另一个项目的验证码"))
        await peer.upsert("knowledge", note(text="另一个项目更新"))
        original = await memoryViews(store)
        other = await memoryViews(peer)
        assert len(original) == len(other) == 1
        assert original[0].entry.memory.text != other[0].entry.memory.text
        assert other[0].entry.memory.revision == 2
    asyncio.run(run())


def test_agent_memory_is_scoped_and_separate_from_main_store(store):
    async def run():
        agent = MemoryStore(store.cwd, store.userRoot, DEFAULT_COMPATIBILITY,
                            today=lambda: TODAY, agentName="reviewer", agentScope="local")
        await agent.upsert("project", note())
        assert not await store.load()
        ctx = ToolContext(str(store.cwd), memoryStore=agent)
        assert "验证码过期" in await makeMemoryReadTool(store).handler({"query": "login"}, ctx)
        with pytest.raises(ToolRejected, match="范围"):
            await agent.upsert("user", note())
    asyncio.run(run())


def test_consolidation_has_lineage_and_cannot_invent_new_facts(store):
    async def run():
        await store.upsert("project", note("one"))
        await store.upsert("project", note("two", "验证码过期要检查真实入口"))
        entries = await store.loadNative("project")
        plan = {"groups": [{"canonical": {"title": "canonical", "text": "检查登录真实入口"},
                            "supersede": ["one", "two"], "reason": "同一旧错"},
                           {"canonical": {"title": "invented", "text": "没有任何来源的新事实"},
                            "supersede": [], "reason": "不应生成"}]}
        result = await applyConsolidationPlan(store, "project", plan, entries, TODAY)
        assert result.merged == 1
        active = await store.load()
        assert len(active) == 1 and set(active[0].memory.parents) == {"one", "two"}
        await store.delete("project/one")
        assert not await store.load()
    asyncio.run(run())


def test_refresh_keeps_tool_pairing_and_original_receipts():
    original = [{"role": "system", "content": "old startup"},
                {"role": "user", "content": "用户的原始任务"},
                {"role": "system", "content": "hook\n[任务相关历史记忆 · 仅供核对]\n旧经验"},
                {"role": "assistant", "tool_calls": [{"id": "m", "function": {"name": "MemoryRead"}}]},
                {"role": "tool", "tool_call_id": "m", "content": "旧笔记正文"}]
    view = refreshMemoryView(original, "new startup")
    assert view[-1]["tool_call_id"] == "m" and "旧笔记正文" not in view[-1]["content"]
    assert original[-1]["content"] == "旧笔记正文" and view[1] == original[1]
    assert view[2]["content"] == "hook\n"


def test_memory_refresh_preserves_archive_proof_without_fabricating_another_tool_result():
    from ruocun.session.archive import save_projection
    from ruocun.session.archive_query import query_archive
    original = [{"role": "system", "content": "startup"},
                {"role": "assistant", "tool_calls": [{"id": "read", "function": {"name": "MemoryRead", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "read", "content": "old memory evidence"}]
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, json TEXT NOT NULL)")
    save_projection(con, "s", "main", original)
    fresh = refreshMemoryView(original, "new startup")
    save_projection(con, "s", "main", fresh, memoryRewrite(original, fresh))
    found = query_archive(con, "s", "main", {"action": "search", "query": "old memory evidence"})
    assert found["items"]
    group = query_archive(con, "s", "main", {"action": "groups", "id": found["items"][0]["id"]})
    assert group["items"][0]["complete"] and len(group["items"][0]["messages"]) == 2
    con.close()


def test_explicit_prefix_refresh_resets_estimates_only_after_commit():
    from ruocun.session.session import Session
    async def run():
        session = Session("old", "synthetic", env={})
        session.lastSentLength = 4
        class Journal:
            async def replace_context(self, candidate, messages, *, reset_prompt=True):
                assert not reset_prompt
                assert candidate.lastSentLength == 4
                candidate.messages = messages
        await refreshMemoryContext(Journal(), session, "new")
        assert session.messages[0]["content"] == "new" and session.lastSentLength == 0
    asyncio.run(run())


def test_source_sessions_remain_pinned_until_memory_is_forgotten(store):
    async def run():
        await store.upsert("project", note(evidence=(EvidenceRef("source-session", "message"),)))
        entry, = await store.load()
        await store.recordEvent(entry, "adopted", session="verification-session", reference="check")
        assert referencedSessions(store.cwd, store.userRoot) == {"source-session", "verification-session"}
        await store.delete("project/login")
        assert not referencedSessions(store.cwd, store.userRoot)
    asyncio.run(run())


def test_cleanup_excludes_memory_evidence_sessions(store, monkeypatch):
    from ruocun.agent import cleanup as maintenance
    async def seed():
        await store.upsert("project", note(evidence=(EvidenceRef("keep", "message"),)))
    asyncio.run(seed())
    root = store.userRoot / "sessions"
    scope = root / "scope"
    for name in ("keep", "discard"):
        directory = scope / name
        directory.mkdir(parents=True)
        (directory / "session.db").touch()
    removed = []
    monkeypatch.setattr(maintenance, "directory_identity", lambda path: None)
    monkeypatch.setattr(maintenance, "inspect_durable_session", lambda *a: {
        "attachments": {}, "runs": [], "checkpoint": {"messages": []},
        "owner_alive": False, "done": True, "updated_at": 0})
    monkeypatch.setattr(maintenance, "prune_durable_session", lambda path, *a, **k: removed.append(path.name) or True)
    maintenance.cleanup(store.cwd, 30, 100 * maintenance.DAY, sessions_dir=scope,
                        runtime=object(), environ={}, protection_root=root)
    assert removed == ["discard"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX process-lock regression; Windows lock needs its native runtime")
def test_process_lease_rejects_concurrent_consolidation_and_releases_after_exit(store):
    from ruocun.memory.coordination import memoryLease
    context = multiprocessing.get_context("fork")
    queue = context.Queue()
    directory = store.cwd / "leases"
    def attempt():
        try:
            with memoryLease(directory, ".consolidation.lock", blocking=False):
                queue.put("acquired")
        except ToolRejected:
            queue.put("busy")
    with memoryLease(directory, ".consolidation.lock"):
        process = context.Process(target=attempt)
        process.start()
        process.join(3)
        assert not process.is_alive() and queue.get(timeout=1) == "busy"
    process = context.Process(target=attempt)
    process.start()
    process.join(3)
    assert not process.is_alive() and queue.get(timeout=1) == "acquired"


def test_event_retention_prunes_old_observations_but_keeps_current_counts(store):
    async def run():
        await store.upsert("project", note())
        entry, = await store.load()
        await store.recordEvent(entry, "recalled", session="s", reference="old")
        store.today = lambda: "2027-04-10"
        assert await store.statistics(entry) == {}
        await store.pruneEvents("project")
        assert not list(store._eventDirectory(entry).glob("*.json"))
        await store.recordEvent(entry, "adopted", session="s", reference="new")
        assert await store.statistics(entry) == {"adopted": 1}
    asyncio.run(run())


def test_controlled_learning_keeps_multi_file_proof_and_rejects_changed_or_forgotten_evidence(store):
    from ruocun.agent.controlled_learning import (
        applyControlledResult,
        observeLearningSources,
        reflectControlled,
    )
    async def run():
        (store.cwd / "login.py").write_text("def login(): return 'current-entry'")
        (store.cwd / "routes.json").write_text('{"login": "current-entry"}')
        messages = [{"role": "user", "content": "以后记住：验证码过期必须通过真实登录入口验证。"},
            {"role": "assistant", "tool_calls": [
                {"id": "read", "function": {"name": "Read", "arguments": '{"path":"login.py"}'}},
                {"id": "config", "function": {"name": "Read", "arguments": '{"path":"routes.json"}'}}]},
            {"role": "tool", "tool_call_id": "read", "content": "def login(): return 'current-entry'"},
            {"role": "tool", "tool_call_id": "config", "content": '{"login": "current-entry"}'},
            {"role": "assistant", "tool_calls": [{"id": "check", "function": {
                "name": "Bash", "arguments": '{"command":"pytest test_login.py"}'}}]},
            {"role": "tool", "tool_call_id": "check", "content": "test_login.py::test_expiry PASSED\n[exit 0]"}]
        snapshots = {}
        observeLearningSources(messages, store.cwd, snapshots)
        title = {"text": "过期验证码检查"}
        async def model(options):
            packet = json.loads(options["messages"][-1]["content"])
            cited = [item for item in packet["evidence"] if item["kind"] in {"file", "validation"}]
            return json.dumps({"memories": [{"category": "verified_procedure", "title": title["text"],
                "text": "验证过期验证码不能登录", "condition": "当前登录路由与验证码逻辑一致时",
                "action": "使用真实登录入口进行过期检查", "source": "login.py",
                "evidence": [{"id": item["id"], "quote": item["text"][:35]} for item in cited]}]}, ensure_ascii=False)
        result = await reflectControlled(messages, options={"model": "synthetic"}, call=model,
                                          cwd=store.cwd, validation_sources=snapshots, store=store)
        (store.cwd / "routes.json").write_text('{"login": "different-entry"}')
        assert (await applyControlledResult(result, store, today=TODAY, sessionId="source"))["added"] == 0
        (store.cwd / "routes.json").write_text('{"login": "current-entry"}')
        assert (await applyControlledResult(result, store, today=TODAY, sessionId="source"))["added"] == 1
        entry, = await store.load()
        assert entry.memory.trust == "evidenced" and entry.memory.applicability
        assert {fingerprint.path for fingerprint in entry.memory.fingerprints} == {"login.py", "routes.json"}
        assert any(proof.session == "source" and proof.toolCallId == "check" and proof.excerpt for proof in entry.memory.evidence)
        await store.delete(f"project/{entry.memory.name}")
        title["text"] = "换一个名字重述旧经验"
        again = await reflectControlled(messages, options={"model": "synthetic"}, call=model,
                                         cwd=store.cwd, validation_sources=snapshots, store=store)
        assert (await applyControlledResult(again, store, today=TODAY, sessionId="source"))["added"] == 0
    asyncio.run(run())
