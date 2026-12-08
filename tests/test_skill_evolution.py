"""Deterministic fixtures test the lifecycle, never claim real-model improvements."""

import asyncio
import json
import subprocess
import sys

import pytest
from test_experience_learning_v2 import setup_lesson, trial
from test_memory_lifecycle_v2 import filesystem  # noqa: F401
from test_memory_lifecycle_v2 import store as store_fixture

from ruocun.skills.convert import makeSkillAdapter
from ruocun.skills.discover import SkillDiscovery
from ruocun.skills.evaluation import acceptance, runEvaluation
from ruocun.skills.evolution import EvolutionStore
from ruocun.skills.runtime import loadInstalledSkills
from ruocun.skills.skills import loadSkills
from ruocun.skills.worker import worker
from ruocun.tools.skill import skillTool
from ruocun.tools.skill_evolve import makeSkillEvolutionTool
from ruocun.tools.types import ToolContext, ToolRejected

store = store_fixture


async def learned(store):
    entry, context, ctx, tool = await setup_lesson(store)
    await trial(entry, context, ctx, tool, "new-one")
    result = await trial(entry, context, ctx, tool, "new-two")
    evolution = EvolutionStore(store, allowSynthetic=True)
    candidate, = evolution.records("candidate")
    assert candidate["id"] in result
    return evolution, entry, candidate


def suite_for(store, tmp_path, *, unknown=False, broken=False):
    subprocess.run(["git", "init", "-q", str(store.cwd)], check=True)
    subprocess.run(["git", "-C", str(store.cwd), "add", "login.py"], check=True)
    subprocess.run(["git", "-C", str(store.cwd), "-c", "user.name=fixture", "-c", "user.email=fixture@local",
                    "commit", "--allow-empty", "-qm", "frozen fixture"], check=True)
    commit = subprocess.check_output(["git", "-C", str(store.cwd), "rev-parse", "HEAD"], text=True).strip()
    authority = tmp_path / "acceptance"
    authority.mkdir(exist_ok=True)
    runner, verifier = authority / "runner.py", authority / "verifier.py"
    runner.write_text("import os,pathlib,json,sys,hashlib\n"
        "root=pathlib.Path.cwd();profile=pathlib.Path(os.environ['RUOCUN_STATE_ROOT'])\n"
        "files=list((root/'.ruocun/skills').glob('*/SKILL.md'))\n"
        "enabled=bool(files) and '--no-skills' not in sys.argv;positive='unrelated' not in sys.argv[-1]\n"
        "body=files[0].read_text(encoding='utf-8') if enabled else ''\n"
        "hashes={p.relative_to(files[0].parent).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in files[0].parent.rglob('*') if p.is_file()} if enabled else {}\n"
        "version=hashlib.sha256(json.dumps({'hashes':hashes},ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()\n"
        "answer='ok' if (not positive or enabled) else 'bad'\n"
        + ("answer='bad' if positive and enabled else answer\n" if broken else "") +
        "(root/'answer.txt').write_text(answer)\n"
        "session=profile/'sessions'/'fixture-model'/'fixture-session';session.mkdir(parents=True)\n"
        "cost=80 if 'CHECK_EVERY_ROW' in body else 100\n"
        + ("" if unknown else "(session/'cache.jsonl').write_text(json.dumps({'prompt':cost,'completion':0})+'\\n')\n") +
        "if enabled and positive:\n"
        " (session/'skill-trace.jsonl').write_text(json.dumps({'kind':'loaded','name':os.environ['RUOCUN_SKILL_EVAL_ONLY'],'version':version})+'\\n')\n")
    verifier.write_text("import pathlib,sys\nsys.exit(0 if pathlib.Path('answer.txt').read_text()=='ok' else 1)\n")
    suite = {"synthetic": True, "model": "synthetic-fixture", "repository": str(store.cwd), "commit": commit,
             "runner": [sys.executable, str(runner)], "repeats": 1, "max_time_ratio": 10,
             "cases": [{"id": split + ("-positive" if positive else "-negative"), "split": split,
                        "expected_skill": positive, "prompt": ("audit CSV " if positive else "unrelated task ") + split,
                        "artifacts": ["answer.txt"], "verifiers": [[sys.executable, str(verifier)]]}
                       for split in ["development", "holdout"] for positive in [True, False]]}
    return suite, runner, verifier


def test_experience_automatically_creates_unpublished_layered_draft(store):
    async def run():
        evolution, entry, candidate = await learned(store)
        assert not await evolution.activeSkills()
        files = evolution.packageFiles(candidate["version"])
        assert "references/experience.md" in files and "references/experience.md" in files["SKILL.md"]
        assert entry.contentDigest in files["references/experience.md"]
        assert candidate["source"] == evolution.source(entry)
    asyncio.run(run())


def test_pending_or_changed_experience_cannot_produce_releasable_skill(store):
    async def run():
        entry, _, _, _ = await setup_lesson(store)
        evolution = EvolutionStore(store)
        with pytest.raises(ToolRejected, match="已复验"):
            await evolution.propose(entry)
        evolution, entry, _ = await learned(store)
        (store.cwd / "login.py").write_text("changed")
        with pytest.raises(ToolRejected, match="已复验"):
            await evolution.propose(entry)
    asyncio.run(run())


def test_three_arm_fresh_evaluation_issues_authenticated_receipt_and_releases(store, tmp_path):
    async def run():
        evolution, entry, candidate = await learned(store)
        suite, _, _ = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "result")
        report = evolution.get("report", receipt)
        assert report["accepted"] and report["synthetic"]
        assert len(report["trials"]) == 12 and {row["mode"] for row in report["trials"]} == {"off", "baseline", "candidate"}
        assert all(row["status"] == "passed" for row in report["trials"] if row["mode"] == "candidate")
        assert not (store.cwd / "answer.txt").exists()
        assert (tmp_path / "result" / "scorecard.json").is_file()
        with pytest.raises(ToolRejected):
            await EvolutionStore(store).publish(candidate["id"], receipt)  # Synthetic never activates in production.
        released = await evolution.publish(candidate["id"], receipt)
        assert released["generation"] == 1
        assert await evolution.publish(candidate["id"], receipt) == released
        skills = await evolution.activeSkills()
        assert len(skills) == 1 and skills[0]["managed"]["releaseVersion"] == candidate["version"]
        # Normal runtime must not load synthetic releases.
        assert await EvolutionStore(store).activeSkills() == []
        await store.delete("project/" + entry.memory.name)
        assert await evolution.activeSkills() == []
    asyncio.run(run())


def test_unknown_usage_is_not_zero_and_blocks_publication(store, tmp_path):
    async def run():
        evolution, _, candidate = await learned(store)
        suite, runner, _ = suite_for(store, tmp_path, unknown=True)
        suite_id = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "unknown")
        report = evolution.get("report", receipt)
        assert not report["accepted"] and "UnknownUsage" in report["reasons"]
        assert report["trials"][0]["usage"]["prompt_tokens"] is None
        with pytest.raises(ToolRejected):
            await evolution.publish(candidate["id"], receipt)
        runner.write_text(runner.read_text() + "\nraise SystemExit(1)\n")
        failed_bootstrap_suite = evolution.registerSuite(suite)
        failed = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], failed_bootstrap_suite, tmp_path / "bootstrap-error")
        assert all(row["status"] == "environment_error" for row in evolution.get("report", failed)["trials"])
    asyncio.run(run())


def test_suite_and_grader_cannot_change_after_registration(store, tmp_path):
    async def run():
        evolution, _, candidate = await learned(store)
        suite, _, verifier = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        verifier.write_text("raise SystemExit(0)")
        with pytest.raises(ToolRejected, match="验收文件已变化"):
            runEvaluation(evolution, candidate["id"], suite_id, tmp_path / "mutated")
        suite["cases"][0]["verifiers"] = [[sys.executable, str(store.cwd / "login.py")]]
        with pytest.raises(ValueError, match="outside"):
            evolution.registerSuite(suite)
        with pytest.raises(ToolRejected):
            await evolution.publish(candidate["id"], "0" * 64)
    asyncio.run(run())


def test_source_revision_or_forget_after_acceptance_blocks_release(store, tmp_path):
    async def run():
        evolution, entry, candidate = await learned(store)
        suite, _, _ = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "result")
        await store.delete("project/" + entry.memory.name)
        with pytest.raises(ToolRejected, match="来源已失效"):
            await evolution.publish(candidate["id"], receipt)
    asyncio.run(run())


def test_two_versions_release_rollback_revocation_and_aba_guard(store, tmp_path):
    async def run():
        evolution, entry, first = await learned(store)
        suite, _, _ = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        first_receipt = await asyncio.to_thread(runEvaluation, evolution, first["id"], suite_id, tmp_path / "v1")
        v1 = await evolution.publish(first["id"], first_receipt)
        second_id = await evolution.propose(entry, name=first["name"], body="CHECK_EVERY_ROW\n按需读取 references/experience.md。",
                                           expectedBase=v1["version"], expectedGeneration=1)
        second_receipt = await asyncio.to_thread(runEvaluation, evolution, second_id, suite_id, tmp_path / "v2")
        v2 = await evolution.publish(second_id, second_receipt)
        assert v2["generation"] == 2
        back = await evolution.rollback(first["name"], expectedVersion=v2["version"], expectedGeneration=2, reason="人工发现回归")
        assert back["version"] == v1["version"] and back["generation"] == 3
        assert (await evolution.activeSkills())[0]["managed"]["releaseVersion"] == v1["version"]
        with pytest.raises(ToolRejected, match="过时候选"):
            await evolution.publish(second_id, second_receipt)
        with pytest.raises(ToolRejected):
            await evolution.rollback(first["name"], expectedVersion=v1["version"], expectedGeneration=1, reason="旧回滚请求")
    asyncio.run(run())


def test_bundle_corruption_and_forged_authority_pointer_fail_closed(store):
    async def run():
        evolution, _, candidate = await learned(store)
        path = evolution.packages / candidate["version"] / "references/experience.md"
        path.write_text("tampered")
        with pytest.raises(ToolRejected, match="已变化"):
            evolution.packageFiles(candidate["version"])
        with evolution.database() as db:
            db.execute("INSERT OR REPLACE INTO active VALUES(?,?)", (candidate["name"], json.dumps({
                "name": candidate["name"], "version": candidate["version"], "generation": 99})))
        with pytest.raises(ToolRejected):
            evolution.state(candidate["name"])
    asyncio.run(run())


def test_skill_tool_checks_resources_dependencies_and_audits_actual_versions(tmp_path):
    async def run():
        directory = tmp_path / "skills" / "csv"
        directory.mkdir(parents=True)
        file = directory / "SKILL.md"
        file.write_text("---\nname: csv\ndescription: audit csv\nrequires-tools: Read,Bash\n---\nRead reference as needed.")
        reference = directory / "references" / "rules.md"
        reference.parent.mkdir()
        reference.write_text("UTC only")
        skill, = await loadSkills(directory)
        ctx = ToolContext(str(tmp_path))
        ctx.skills = [skill]
        ctx.availableToolNames = lambda: {"Read"}
        assert "依赖" in await skillTool.handler({"name": "csv"}, ctx)
        ctx.availableToolNames = lambda: {"Read", "Bash"}
        events = []
        ctx.recordSkillVersion = events.append
        assert "版本:" in await skillTool.handler({"name": "csv"}, ctx)
        assert events[0]["version"] == skill["version"] and events[0]["resources"] == skill["resources"]
        reference.write_text("changed rule")
        assert "版本已变化" in await skillTool.handler({"name": "csv"}, ctx)
    asyncio.run(run())


def test_refresh_is_two_phase_and_conditional_install_joins_same_pool(tmp_path):
    async def run():
        native = tmp_path / ".ruocun" / "skills" / "csv"
        native.mkdir(parents=True)
        file = native / "SKILL.md"
        file.write_text("---\nname: csv\ndescription: old\n---\nold body")
        active = await loadSkills(native)
        discovery = SkillDiscovery(tmp_path, disk_enabled=True)
        file.write_text("---\nname: csv\ndescription: new\npaths: **/*.csv\n---\nnew body")
        proposal = await discovery.prepare([], active, disabled=frozenset())
        assert active[0]["body"] == "old body" and proposal.pending[0]["body"] == "new body"
        assert await discovery.prepare([], active, disabled=frozenset()) == proposal  # Saving failed: no commit.
        discovery.confirm(proposal, active)
        assert not active
        installed = await loadInstalledSkills(native.parent, active, frozenset())
        rust = await discovery.prepare(["input.rs"], active, disabled=frozenset(), incoming=installed)
        assert not rust.discovered and not rust.activated
        discovery.confirm(rust, active)
        csv = await discovery.prepare(["input.csv"], active, disabled=frozenset())
        discovery.confirm(csv, active)
        assert active[0]["body"] == "new body"
    asyncio.run(run())


def test_external_adaptation_preserves_negative_constraints_and_never_calls_model(tmp_path):
    async def run():
        async def forbidden_call(*args):
            raise AssertionError("No model rewrite allowed")
        original = "不能修改生产配置。用 `read_file` 读取配置，参考 plugin:audit。"
        adapter = makeSkillAdapter(toolNames={"Read"}, catalog="Read", callFlash=forbidden_call, userRoot=tmp_path)
        adapted = await adapter(original)
        assert adapted.endswith(original) and "read_file → Read" in adapted and "plugin:audit" in adapted
    asyncio.run(run())


def test_proposal_tool_rejects_stale_memory_snapshot_and_manual_skill_collision(store):
    async def run():
        evolution, entry, candidate = await learned(store)
        ctx = ToolContext(str(store.cwd))
        ctx.memoryStore = store
        ctx.availableToolNames = lambda: {"Read"}
        tool = makeSkillEvolutionTool(store)
        args = {"action": "propose", "name": candidate["name"], "generation": 0,
                "memory": "project/" + entry.memory.name, "memory_digest": "old"}
        with pytest.raises(ToolRejected, match="正文版本"):
            await tool.handler(args, ctx)
        args["memory_digest"] = entry.contentDigest
        ctx.skills = [{"name": candidate["name"], "body": "manual"}]
        with pytest.raises(ToolRejected, match="人工"):
            await tool.handler(args, ctx)
    asyncio.run(run())


def test_incomplete_trials_and_unknown_outcomes_cannot_be_accepted():
    suite = {"cases": [{"id": "one"}], "repeats": 1}
    assert not acceptance([], suite, hasBaseline=False)[0]


def test_worker_recovers_receipt_without_reexecution_and_does_not_retry_unknown_job(store, tmp_path):
    async def run():
        evolution, entry, candidate = await learned(store)
        suite, _, _ = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "completed-before-crash")
        result = await worker(evolution, suite_id, tmp_path / "worker-unused", 1)
        assert result[0]["status"] == "released" and not (tmp_path / "worker-unused").exists()
        second = await evolution.propose(entry, name=candidate["name"], body="CHECK_EVERY_ROW", expectedBase=candidate["version"], expectedGeneration=1)
        with evolution.database() as db:
            evolution._put(db, "job", {"candidate": second, "suite": suite_id})
        result = await worker(evolution, suite_id, tmp_path / "unknown-not-retried", 1)
        assert result[0]["status"] == "outcome_unknown" and result[0]["retry"] is False
        assert not (tmp_path / "unknown-not-retried").exists()
    asyncio.run(run())


def test_monitor_real_failed_acceptance_rolls_back_and_forget_disables_active_version(store, tmp_path):
    async def run():
        evolution, entry, candidate = await learned(store)
        suite, _, verifier = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "release")
        await evolution.publish(candidate["id"], receipt)
        verifier.write_text("raise SystemExit(1)\n")
        inspection_suite = evolution.registerSuite(suite)  # Operator registers new acceptance version explicitly.
        failed = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], inspection_suite, tmp_path / "inspection")
        disabled = await evolution.rollbackAfterInspection(candidate["name"], failed)
        assert disabled["version"] is None and not await evolution.activeSkills()
        assert evolution.records("rollback")
        await store.delete("project/" + entry.memory.name)
        assert not await evolution.activeSkills()
    asyncio.run(run())


def test_simultaneous_candidates_use_generation_cas_and_stale_source_blocks_active_loader(store, tmp_path):
    async def run():
        evolution, entry, first = await learned(store)
        second = await evolution.propose(entry, name=first["name"], body="另一份候选，同一基线。", expectedGeneration=0)
        suite, _, _ = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        receipt1 = await asyncio.to_thread(runEvaluation, evolution, first["id"], suite_id, tmp_path / "one")
        receipt2 = await asyncio.to_thread(runEvaluation, evolution, second, suite_id, tmp_path / "two")
        await evolution.publish(first["id"], receipt1)
        with pytest.raises(ToolRejected, match="过时候选"):
            await evolution.publish(second, receipt2)
        (store.cwd / "login.py").write_text("new code")
        assert await evolution.activeSkills() == []
    asyncio.run(run())


def test_model_tool_exposes_no_grader_publication_or_rollback_action(store):
    async def run():
        evolution, entry, candidate = await learned(store)
        ctx = ToolContext(str(store.cwd))
        ctx.memoryStore = store
        ctx.availableToolNames = lambda: {"Read"}
        tool = makeSkillEvolutionTool(store)
        assert tool.schema["properties"]["action"]["enum"] == ["status", "propose"]
        before = evolution.state(candidate["name"])
        await store.delete("project/" + entry.memory.name)
        assert await evolution.activeSkills() == [] and evolution.state(candidate["name"]) == before
    asyncio.run(run())


def test_holdout_requires_distinct_inputs_and_operator_fixtures_are_frozen(store, tmp_path):
    async def run():
        evolution, _, _ = await learned(store)
        suite, _, _ = suite_for(store, tmp_path)
        suite["cases"][2]["prompt"] = suite["cases"][0]["prompt"]
        with pytest.raises(ValueError, match="holdout"):
            evolution.registerSuite(suite)
        external = tmp_path / "acceptance" / "holdout.csv"
        external.write_text("id,time\n1,missing-Z\n")
        suite["cases"][2]["inputs"] = [{"file": str(external), "path": "export.csv"}]
        suite_id = evolution.registerSuite(suite)
        assert str(external) in evolution.get("suite", suite_id)["frozen_files"]
        suite["cases"][2]["inputs"][0]["path"] = "../escape.csv"
        with pytest.raises(ValueError):
            evolution.registerSuite(suite)
    asyncio.run(run())


def test_inspection_does_not_restore_a_baseline_that_also_fails(store, tmp_path):
    async def run():
        evolution, entry, candidate = await learned(store)
        suite, _, verifier = suite_for(store, tmp_path)
        suite_id = evolution.registerSuite(suite)
        first = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "v1")
        version1 = await evolution.publish(candidate["id"], first)
        second_id = await evolution.propose(entry, name=candidate["name"], body="CHECK_EVERY_ROW", expectedBase=version1["version"], expectedGeneration=1)
        second = await asyncio.to_thread(runEvaluation, evolution, second_id, suite_id, tmp_path / "v2")
        await evolution.publish(second_id, second)
        verifier.write_text("raise SystemExit(1)\n")
        changed_suite = evolution.registerSuite(suite)
        failed = await asyncio.to_thread(runEvaluation, evolution, second_id, changed_suite, tmp_path / "failed-inspection")
        result = await evolution.rollbackAfterInspection(candidate["name"], failed)
        assert result["version"] is None and not await evolution.activeSkills()
    asyncio.run(run())


def test_managed_conditional_refresh_preserves_confirmed_activation(tmp_path):
    async def run():
        discovery = SkillDiscovery(tmp_path, disk_enabled=True)
        original = {"name": "learned-csv", "description": "CSV checks", "body": "old", "version": "one", "paths": ["**/*.csv"],
                    "managed": {"generation": "1"}, "activated": True}
        active = [original]
        incoming = {key: value for key, value in original.items() if key != "activated"}
        candidate = await discovery.prepare([], active, disabled=frozenset(), incoming=[incoming], reconcileManaged=True)
        assert not candidate.removed and not candidate.discovered
        discovery.confirm(candidate, active)
        incoming = {**incoming, "body": "new", "version": "two", "managed": {"generation": "2"}}
        candidate = await discovery.prepare([], active, disabled=frozenset(), incoming=[incoming], reconcileManaged=True)
        assert active[0]["body"] == "old" and candidate.discovered[0]["body"] == "new"
        discovery.confirm(candidate, active)
        assert active[0]["body"] == "new" and active[0]["activated"]
    asyncio.run(run())


@pytest.mark.parametrize("attack", ["tamper", "wrong-version"])
def test_evaluation_rejects_changed_seed_package_and_wrong_loaded_version(store, tmp_path, attack):
    async def run():
        evolution, _, candidate = await learned(store)
        suite, runner, _ = suite_for(store, tmp_path)
        script = runner.read_text()
        if attack == "tamper":
            script += "\nif enabled: files[0].write_bytes(files[0].read_bytes()+b'\\nchanged workflow')\n"
        else:
            script = script.replace("'version':version", "'version':'wrong'")
        runner.write_text(script)
        suite_id = evolution.registerSuite(suite)
        receipt = await asyncio.to_thread(runEvaluation, evolution, candidate["id"], suite_id, tmp_path / "invalid")
        report = evolution.get("report", receipt)
        assert not report["accepted"]
        assert any(row["status"] != "passed" for row in report["trials"] if row["mode"] == "candidate")
        evolution.packageFiles(candidate["version"])  # The original outside-workspace bundle is intact.
        with pytest.raises(ToolRejected):
            await evolution.publish(candidate["id"], receipt)
    asyncio.run(run())
