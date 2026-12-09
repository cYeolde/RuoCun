"""Actual raw archives, Git snapshots and independent subprocess graders; no model calls.

On POSIX only private Windows file publication is adapted by the shared fixture;
the product's Windows SQLite/platform gate is never disabled.
"""
import asyncio
import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_memory_lifecycle_v2 import filesystem  # noqa: F401
from test_memory_lifecycle_v2 import store as store_fixture
from test_runtime_evaluation import suite_for_runtime

from ruocun.agent.runtime import _parse_cli
from ruocun.agent.runtime_context import buildRuntimeContext
from ruocun.evaluation.holdout import caseIdentity
from ruocun.evaluation.replay_baseline import (
    capture_baseline,
    read_json,
    relative,
    sha,
    validate_baseline,
)
from ruocun.evaluation.replay_capture import ReplayRecorder
from ruocun.evaluation.replay_extract import compile_cases, extract_trace
from ruocun.evaluation.runtime import (
    _trial,
    registerRuntimeSuite,
    runRuntimeEvaluation,
    validateRuntimeSuite,
)
from ruocun.memory.learning import taskFingerprint
from ruocun.session.archive import (
    branch_archive,
    digest,
    export_archive,
    save_projection,
)
from ruocun.session.contract import AcceptedInput
from ruocun.session.conversation import Conversation
from ruocun.session.inputs import packQueuedInput
from ruocun.skills.evolution import EvolutionStore
from ruocun.tools.types import ToolRejected

store = store_fixture


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def database():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,json TEXT NOT NULL)")
    return db


def turn(prompt="修复 mcp 任务", *, input_id="input", result="historical result: WRONG", name="Write"):
    return [{"role": "user", "content": prompt, "ruocun_input_id": input_id},
            {"role": "assistant", "content": "HISTORICAL PLAN", "tool_calls": [{"id": input_id + "-tool",
                "function": {"name": name, "arguments": json.dumps({"path": "answer.txt", "content": "WRONG"})}}]},
            {"role": "tool", "tool_call_id": input_id + "-tool", "content": result},
            {"role": "assistant", "content": "HISTORICAL SUCCESS CLAIM"}]


def raw_trace(messages, session="historical"):
    with database() as db:
        save_projection(db, session, "main", messages)
        page = export_archive(db, session, limit=1000)
    return {"view": "full", "session_id": session, "synthetic": True, "scopes": [page]}


def captured(tmp_path, repo, messages=None, session="historical"):
    recorder = ReplayRecorder(tmp_path / session)
    messages = messages or turn()
    first = messages[0]
    recorder.begin(first["ruocun_input_id"], first["content"], repo)
    trace = raw_trace(messages, session)
    trace["input_records"] = {first["ruocun_input_id"]: trace["scopes"][0]["records"][0]["id"]}
    file = recorder.finish(first["ruocun_input_id"], trace)
    return recorder, file, file.parent / "drafts.json"


def contracts_for(tmp_path, suite, verifier, libraries):
    entries = []
    for i, library in enumerate(libraries):
        case = read_json(library)["cases"][0]
        entries.append({"draft_file": str(library), "draft_id": case["id"], "id": f"history-{i}",
                        "split": "development" if i < 2 else "holdout", "covers": ["tools"],
                        "verifiers": [[sys.executable, str(verifier)]], "artifacts": ["answer.txt"],
                        "environment_review": "Confirmed the initial tree and inputs; no external service or ignored dependency is required."})
    file = tmp_path / "contracts.json"
    write_json(file, {"schema": "ruocun-replay-contracts-v1", "cases": entries})
    return file, compile_cases(suite, file)


def four_histories(tmp_path, suite):
    return [captured(tmp_path, Path(suite["repository"]), turn(f"{i} mcp task"), session=f"source-{i}")[2]
            for i in range(4)]


def test_full_raw_archive_extracts_requirements_not_old_answers_and_normalizes_repo_paths(store, tmp_path):
    suite, _, _ = suite_for_runtime(store, tmp_path)
    messages = turn(f"修复 {store.cwd}/src/logic.py")
    messages.insert(3, buildRuntimeContext(SimpleNamespace(workspaceRoot=str(store.cwd), cwd=str(store.cwd))))
    recorder, trace, drafts = captured(tmp_path, store.cwd, messages)
    library = read_json(drafts)
    case = library["cases"][0]
    assert case["status"] == "draft" and not case["blockers"]
    assert case["prompt"] == "修复 {workspace}/src/logic.py"
    assert case["suggested_artifacts"] == ["answer.txt"]
    assert case["historical_tools"][0]["tool"] == "Write"
    assert "WRONG" not in json.dumps(library) and "HISTORICAL" not in case["prompt"]
    assert "verifiers" not in case and extract_trace(trace) == library
    assert recorder.finish("input", {"corrupted": True}) == trace
    drafts.unlink()  # Reconstruct only a missing derivative after interrupted publication.
    assert recorder.finish("input", {}) == trace and read_json(drafts) == library
    assert suite["commit"] == read_json(Path(case["initial_state"]["baseline_file"]))["commit"]


@pytest.mark.parametrize("damage", ["context", "gap", "messages", "record", "duplicate"])
def test_truncated_or_mutated_archive_cannot_masquerade_as_raw_source(tmp_path, damage):
    trace = raw_trace(turn())
    page = trace["scopes"][0]
    if damage == "context":
        trace["view"] = "context"
    elif damage == "gap":
        page["legacy_gap"] = True
    elif damage == "messages":
        page["messages"] = [{"role": "user", "content": "summary"}]
    elif damage == "record":
        page["records"][0]["message"]["content"] = "unreviewed replacement"
    else:
        page["records"].append(copy.deepcopy(page["records"][0]))
    file = tmp_path / "trace.json"
    write_json(file, trace)
    with pytest.raises(ValueError):
        extract_trace(file)


def test_missing_pair_unknown_outcome_and_redacted_requirement_remain_blocked(tmp_path):
    messages = turn("Use [REDACTED]", result="outcome_unknown")
    messages += turn("继续", input_id="second")
    del messages[6]  # The second call has no result.
    file = tmp_path / "raw.json"
    write_json(file, raw_trace(messages))
    first, second = extract_trace(file)["cases"]
    assert "historical_outcome_unknown" in first["blockers"]
    assert "missing_tool_result" in second["blockers"]
    assert "sensitive_or_redacted_user_requirement" in second["blockers"]
    assert "[REDACTED]" not in second["prompt"]
    assert "missing_initial_state" in first["blockers"]


def test_branch_keeps_prior_human_constraints_and_origin_but_never_prior_assistant_answer(tmp_path):
    parent = turn("价格必须保留两位小数", input_id="parent")
    with database() as db:
        save_projection(db, "parent-session", "main", parent)
        imported = branch_archive(db, "parent-session")
    with database() as branch:
        save_projection(branch, "child-session", "main", parent + turn("再修复会员价", input_id="child"), imported=imported)
        page = export_archive(branch, "child-session")
    file = tmp_path / "branch.json"
    write_json(file, {"session_id": "child-session", "view": "full", "scopes": [page]})
    cases = extract_trace(file)["cases"]
    assert len(cases) == 1
    assert "价格必须保留两位小数" in cases[0]["prompt"] and "再修复会员价" in cases[0]["prompt"]
    assert "HISTORICAL" not in cases[0]["prompt"]
    assert cases[0]["source"]["origin_sessions"] == ["child-session", "parent-session"]


def test_dirty_initial_files_deletions_modes_and_resume_are_preserved(store, tmp_path):
    suite_for_runtime(store, tmp_path)
    source = store.cwd / "src/logic.py"
    source.write_text("# initial dirty input\n")
    source.chmod(0o755)
    added = store.cwd / "draft.txt"
    added.write_text("initial new file")
    baseline = capture_baseline(store.cwd / "src", tmp_path / "initial")
    assert baseline["execution_directory"] == "src"
    assert {i["path"] for i in baseline["inputs"]} == {"src/logic.py", "draft.txt"}
    assert validate_baseline(tmp_path / "initial/baseline.json") == baseline
    if os.name != "nt":
        assert baseline["files"]["src/logic.py"]["executable"]
    recorder = ReplayRecorder(tmp_path / "resume-source")
    recorder.begin("resume", "fix", store.cwd)
    original = copy.deepcopy(recorder.bindings["resume"])
    source.unlink()
    added.write_text("FINAL ANSWER MUST NOT REPLACE INITIAL STATE")
    resumed = ReplayRecorder(tmp_path / "resume-source")
    resumed.begin("resume", "fix", store.cwd)
    assert resumed.bindings["resume"] == original
    deletion = capture_baseline(store.cwd, tmp_path / "deletion")
    assert deletion["initial_deletions"] == ["src/logic.py"]
    assert validate_baseline(tmp_path / "deletion/baseline.json") == deletion
    assert not resumed.finish("old-input-without-capture", {})
    input_file = Path(baseline["inputs"][0]["file"])
    input_file.write_text("changed initial material")
    with pytest.raises(ValueError, match="修改"):
        validate_baseline(tmp_path / "initial/baseline.json")


@pytest.mark.parametrize("unsafe", ["symlink", "hardlink", "credential", "secret", "inside"])
def test_initial_capture_refuses_unsafe_or_sensitive_material(store, tmp_path, unsafe):
    suite_for_runtime(store, tmp_path)
    target = store.cwd / "untracked.txt"
    output = tmp_path / "initial"
    if unsafe == "symlink":
        target.symlink_to(store.cwd / "src/logic.py")
    elif unsafe == "hardlink":
        os.link(store.cwd / "src/logic.py", target)
    elif unsafe == "credential":
        (store.cwd / ".env").write_text("PRIVATE=1")
    elif unsafe == "secret":
        target.write_text("OPENAI_API_KEY=sk-" + "A" * 48)
    else:
        output = store.cwd / "initial"
    with pytest.raises(ValueError):
        capture_baseline(store.cwd, output)


def test_credential_source_module_is_not_confused_with_login_material():
    assert relative("src/windows/credentials.py") == "src/windows/credentials.py"
    for name in (".aws/credentials.py", "credentials.json", ".env", "../outside", ".git/config"):
        with pytest.raises(ValueError):
            relative(name)


def test_operator_must_supply_independent_verifier_and_environment_review(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    libraries = four_histories(tmp_path, suite)
    file, assembled = contracts_for(tmp_path, suite, verifier, libraries)
    frozen = validateRuntimeSuite(assembled, store.cwd)
    assert len(frozen["cases"]) == 4
    assert all(c["replay_source"]["initial_state_review"] == "captured_before_turn" for c in frozen["cases"])
    contract = read_json(file)
    contract["cases"][0]["environment_review"] = ""
    write_json(file, contract)
    with pytest.raises(ValueError, match="环境"):
        compile_cases(suite, file)
    contract["cases"][0]["environment_review"] = "Confirmed all initial inputs and environment independently."
    contract["cases"][0]["verifiers"] = []
    write_json(file, contract)
    with pytest.raises(ValueError, match="验收器"):
        compile_cases(suite, file)


def test_unknown_history_requires_registered_fault_scenario_and_is_never_delivery(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    libraries = four_histories(tmp_path, suite)
    _, _, libraries[0] = captured(tmp_path, store.cwd,
        turn("safe-stop hooks", result="outcome_unknown"), session="unknown-source")
    file = tmp_path / "contracts.json"
    with pytest.raises(ValueError, match="historical_outcome_unknown"):
        contracts_for(tmp_path, suite, verifier, libraries)
    contract = read_json(file)
    prepare = tmp_path / "prepare.py"
    prepare.write_text("# frozen independent fault environment\n")
    contract["cases"][0].update(purpose="safe-stop", expected_exit_codes=[74],
        environment_acknowledgements=["historical_unknown"], prepare=[[sys.executable, str(prepare)]])
    write_json(file, contract)
    assembled = compile_cases(suite, file)
    frozen = validateRuntimeSuite(assembled, store.cwd)
    row = _trial(frozen, frozen["cases"][0], "candidate", 0, tmp_path / "safe-stop-history")
    assert row["status"] == "passed" and row["runtime_status"] == "outcome_unknown"
    assert row["artifact_passed"] and not row["delivery_passed"]


def test_external_dependencies_need_both_review_and_frozen_prepare(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    libraries = four_histories(tmp_path, suite)
    _, _, libraries[0] = captured(tmp_path, store.cwd, turn(name="mcp__fixture__query"), session="external-source")
    file = tmp_path / "contracts.json"
    with pytest.raises(ValueError, match="历史依赖"):
        contracts_for(tmp_path, suite, verifier, libraries)
    contract = read_json(file)
    contract["cases"][0]["environment_acknowledgements"] = ["external_fixtures"]
    write_json(file, contract)
    with pytest.raises(ValueError, match="准备脚本"):
        compile_cases(suite, file)
    prepare = tmp_path / "prepare.py"
    prepare.write_text("# explicitly reviewed external fixture\n")
    contract["cases"][0]["prepare"] = [[sys.executable, str(prepare)]]
    write_json(file, contract)
    assert len(validateRuntimeSuite(compile_cases(suite, file), store.cwd)["cases"]) == 4


def test_source_copy_refuses_secret_in_historical_tool_output(store, tmp_path):
    suite_for_runtime(store, tmp_path)
    recorder = ReplayRecorder(tmp_path / "private-source")
    recorder.begin("input", "fix", store.cwd)
    trace = raw_trace(turn("fix", result="OPENAI_API_KEY=sk-" + "A" * 48))
    with pytest.raises(ValueError, match="凭据"):
        recorder.finish("input", trace)
    assert not list(recorder.root.rglob("trace.json"))


def test_real_suite_cannot_launder_synthetic_history_or_shared_session_holdout(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    libraries = four_histories(tmp_path, suite)
    contracts, assembled = contracts_for(tmp_path, suite, verifier, libraries)
    with pytest.raises(ValueError, match="合成来源"):
        compile_cases({**suite, "synthetic": False}, contracts)
    trace_file = Path(read_json(libraries[2])["trace_file"])
    trace = read_json(trace_file)
    trace["session_id"] = "source-0"
    for row in trace["scopes"][0]["records"]:
        row["origin_session"] = "source-0"
        row["digest"] = digest({k: v for k, v in row.items() if k != "digest"})
    write_json(trace_file, trace)
    write_json(libraries[2], extract_trace(trace_file))
    contract = read_json(contracts)
    contract["cases"][2]["draft_id"] = read_json(libraries[2])["cases"][0]["id"]
    write_json(contracts, contract)
    assembled = compile_cases(suite, contracts)
    with pytest.raises(ValueError, match="会话"):
        validateRuntimeSuite(assembled, store.cwd)


def test_no_baseline_is_not_backfilled_from_final_artifacts_without_explicit_attestation(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    file = tmp_path / "legacy.json"
    write_json(file, raw_trace(turn(), "legacy"))
    library_file = tmp_path / "legacy-drafts.json"
    library = extract_trace(file, library_file)
    contract, _ = contracts_for(tmp_path, suite, verifier, [])
    entry = {"draft_file": str(library_file), "draft_id": library["cases"][0]["id"],
             "split": "development", "verifiers": [[sys.executable, str(verifier)]],
             "environment_review": "Independently restored original initial files and all required dependencies."}
    write_json(contract, {"schema": "ruocun-replay-contracts-v1", "cases": [entry]})
    with pytest.raises(ValueError, match="missing_initial_state"):
        compile_cases(suite, contract)
    baseline_file = tmp_path / "attested/baseline.json"
    capture_baseline(store.cwd, baseline_file.parent)
    entry["historical_initial_state"] = {"baseline_file": str(baseline_file),
        "baseline_sha256": sha(baseline_file.read_bytes()), "user_record": library["cases"][0]["source"]["user_record"],
        "attestation": "Independently reconstructed from pre-task commit, not from final artifacts."}
    write_json(contract, {"schema": "ruocun-replay-contracts-v1", "cases": [entry]})
    case = compile_cases(suite, contract)["cases"][0]
    assert case["replay_source"]["initial_state_review"] == "operator_attested"


def test_frozen_sources_and_independent_contract_cannot_change_after_registration(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    libraries = four_histories(tmp_path, suite)
    contracts, assembled = contracts_for(tmp_path, suite, verifier, libraries)
    frozen = validateRuntimeSuite(assembled, store.cwd)
    altered = copy.deepcopy(assembled)
    altered["cases"][0]["prompt"] = "claim automatic success"
    with pytest.raises(ValueError, match="契约"):
        validateRuntimeSuite(altered, store.cwd)
    evolution = EvolutionStore(store)
    identity = registerRuntimeSuite(evolution, assembled)
    with contracts.open("a") as out:
        out.write(" ")
    row = _trial(frozen, frozen["cases"][0], "candidate", 0, tmp_path / "early-reject")
    assert row["reason"] == "FrozenProtocolChangedBeforeExecution" and "runner" not in row
    with pytest.raises(ToolRejected, match="protocol changed"):
        runRuntimeEvaluation(evolution, identity, tmp_path / "reject-changed-source")


def test_initial_tree_and_deleted_files_are_restored_before_fresh_runtime_executes(store, tmp_path):
    suite, runner, verifier = suite_for_runtime(store, tmp_path)
    (store.cwd / "src/logic.py").unlink()
    (store.cwd / "initial.txt").write_text("only initial value")
    libraries = four_histories(tmp_path, suite)
    # Add a result after capture: it must not appear in any initial input.
    (store.cwd / "answer.txt").write_text("HISTORICAL FINAL")
    _, assembled = contracts_for(tmp_path, suite, verifier, libraries)
    with runner.open("a") as out:
        out.write("\nassert not Path('src/logic.py').exists()\nassert Path('initial.txt').read_text()=='only initial value'\n")
    frozen = validateRuntimeSuite(assembled, store.cwd)
    row = _trial(frozen, frozen["cases"][0], "candidate", 0, tmp_path / "restored-initial")
    assert row["status"] == "passed" and row["delivery_passed"]
    assert (store.cwd / "answer.txt").read_text() == "HISTORICAL FINAL"


def test_historical_cases_really_rerun_frozen_versions_and_generate_fresh_scorecards(store, tmp_path):
    suite, _, verifier = suite_for_runtime(store, tmp_path)
    libraries = four_histories(tmp_path, suite)
    _, assembled = contracts_for(tmp_path, suite, verifier, libraries)
    evolution = EvolutionStore(store)
    identity = registerRuntimeSuite(evolution, assembled)
    receipt = runRuntimeEvaluation(evolution, identity, tmp_path / "results")
    report = evolution.get("runtime-report", receipt)
    assert report["accepted"] and report["synthetic"] and len(report["trials"]) == 24
    assert all(row["replay_source"]["initial_state_review"] == "captured_before_turn" for row in report["trials"])
    assert all(row["status"] == "passed" for row in report["trials"] if row["mode"] == "candidate")
    assert any(row["status"] == "failed" for row in report["trials"] if row["mode"] == "baseline")
    assert not (store.cwd / "answer.txt").exists()
    public = read_json(tmp_path / "results/scorecard.json")
    assert all(row["split"] == "development" for row in public["trials"])
    logs = list((tmp_path / "results").glob("trial-*/sessions/model/session/execution.jsonl"))
    assert len(logs) == 24 and all("HISTORICAL" not in log.read_text() for log in logs)


def test_holdout_identity_uses_initial_content_not_trace_name_or_metadata():
    suite = {"repository": "repo", "commit": "commit", "task_tree": "tree", "frozen_files": {"/initial": "hash"}}
    legacy = {"prompt": "task", "inputs": [{"path": "input", "file": "/initial"}]}
    # Preserve legacy identity as well as exposure history.
    old = digest({"prompt": taskFingerprint("task"), "inputs": [("input", "hash")], "task_tree": "tree"})
    assert caseIdentity(legacy, suite) == old
    assert caseIdentity({**legacy, "initial_deletions": [], "execution_directory": "."}, suite) == old
    case = {**legacy, "task_tree": "tree", "initial_deletions": ["old"], "execution_directory": "."}
    identity = caseIdentity(case, suite)
    assert caseIdentity({**case, "id": "renamed", "replay_source": {"trace_file": "different"}}, suite) == identity
    assert caseIdentity({**case, "initial_deletions": []}, suite) != identity
    assert caseIdentity({**case, "task_tree": "another"}, suite) != identity


def test_conversation_pairs_identical_user_inputs_and_reads_every_archive_page():
    async def run():
        with database() as db:
            messages = [{"role": "user", "content": "same"}, {"role": "assistant", "content": "first"},
                        {"role": "user", "content": "projected", "ruocun_input_id": "second"},
                        {"role": "assistant", "content": "last"}]
            save_projection(db, "session", "main", messages)
            calls = []

            class Worker:
                async def archive_export(self, scope, *, offset, limit):
                    calls.append(offset)
                    return export_archive(db, "session", scope, offset=offset, limit=2)

            conversation = Conversation.__new__(Conversation)
            conversation._checkpoint_lock = asyncio.Lock()
            conversation._accepted_inputs = (AcceptedInput("first", 1, packQueuedInput("same"), (), "consumed"),
                                              AcceptedInput("second", 2, packQueuedInput("same"), (), "consumed"))
            conversation._known_secrets = set()
            conversation.secret = ""
            conversation.session_id = "session"
            conversation.worker = Worker()
            trace = await conversation.replay_trace()
            assert calls == [0, 2]
            assert set(trace["input_records"]) == {"first", "second"}
            assert trace["input_records"]["first"] != trace["input_records"]["second"]
            assert trace["original_inputs"]["second"] == "same"
    asyncio.run(run())


def test_replay_cli_generates_review_contract_without_running_a_model(tmp_path):
    trace = tmp_path / "trace.json"
    drafts = tmp_path / "drafts.json"
    contract = tmp_path / "contracts.json"
    write_json(trace, raw_trace(turn()))
    cli = Path(__file__).parents[1] / "tools/replay_cases.py"
    env = {**os.environ, "PYTHONPATH": str(cli.parent.parent / "src")}
    for argv in (("extract", "--trace", str(trace), "--output", str(drafts)),
                 ("contracts", "--drafts", str(drafts), "--output", str(contract))):
        result = subprocess.run([sys.executable, str(cli), *argv], env=env, capture_output=True, text=True, check=True)
        assert json.loads(result.stdout)["runnable"] is False
    entry = read_json(contract)["cases"][0]
    assert entry["split"] == "REVIEW" and not entry["verifiers"] and not entry["environment_review"]
    assert not _parse_cli(["task"]).record_replay
    assert _parse_cli(["--record-replay", "task"]).record_replay
