"""Persist the one automatic recovery attempt before admitting it."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="requires the controlled Windows SQLite runtime")
@pytest.mark.parametrize("finish_attempt, merge_file", [(False, False), (True, False), (False, True)])
def test_recovery_attempt_survives_reopen(tmp_path, finish_attempt, merge_file):
    import ruocun

    code = r'''
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[3])
from ruocun.session.contract import FileMergeIntent, RecoveryAttempt, StoreError, ToolRef
from ruocun.session.conversation import Conversation
from ruocun.session.runtime import verify_controlled_runtime, verify_official_archive
from ruocun.session.session import Session

root = Path(sys.argv[1])
runtime = verify_controlled_runtime(verify_official_archive(Path(sys.argv[2]), root / "dll"))
finish_attempt = sys.argv[4] == "True"
merge_file = sys.argv[5] == "True"
ref = ToolRef("main", "one")
evidence = {
    "relative_path": "sample.txt", "before_sha256": "1" * 64, "after_sha256": "2" * 64,
    "edit_merge": {"base": "old", "start": 0, "end": 3, "replacement": "new", "directory_identities": [[1, 2]]},
}
observed = {
    "source": "workspace-read", "status": "conflict", "reason": "合成冲突", "currentSha256": "3" * 64,
}
merged = {**observed, "status": "merge_satisfied", "reason": "已核验合成合并", "currentSha256": "4" * 64}

async def open_conversation(*, resume):
    session = Session("system", "synthetic", env={})
    store = await Conversation.open(root / "session", "one", root, runtime,
                                    session, "synthetic-key", resume=resume)
    return session, store

async def scenario():
    session, store = await open_conversation(resume=False)
    try:
        item = await store.queue_user(session, "合成写入")
        assert await store.consume_user(session, item.input_id)
        await store.set_foreground_state(session, "running")
        await store.worker.enqueue_foreground_recovery({"input": item.input_id, "calls": ["one"]}).wait()
        assert not await store.worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        if merge_file:
            await store.intent("one", "Edit", '{"path":"sample.txt","old_string":"old","new_string":"new"}', True)
            await store.worker.enqueue_file_evidence(ref, evidence).wait()
        else:
            await store.intent("one", "Write", '{"path":"sample.txt","content":"sample"}', True)
    finally:
        await store.close()

    session, store = await open_conversation(resume=True)
    try:
        worker = store.worker
        before = await worker.load_recovery_view()
        assert before.tool_records[0].state == "outcome_unknown"
        assert before.recovery_attempt is None
        if merge_file:
            await worker.enqueue_file_observation(ref, evidence, observed).wait()
            assert not await worker.enqueue_file_merge_intent(item.input_id, ref, evidence, "3" * 64, "4" * 64).wait()
        assert not await worker.enqueue_claim_recovery_attempt("unrelated-input").wait()
        assert await worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        assert not await worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        assert (await worker.load_recovery_view()).recovery_attempt == RecoveryAttempt(item.input_id, "claimed")
        if merge_file:
            assert not await worker.enqueue_file_merge_intent(item.input_id, ref, evidence, "5" * 64, "4" * 64).wait()
            assert await worker.enqueue_file_merge_intent(item.input_id, ref, evidence, "3" * 64, "4" * 64).wait()
            assert not await worker.enqueue_file_merge_intent(item.input_id, ref, evidence, "3" * 64, "4" * 64).wait()
        else:
            # Moving to another tool batch still belongs to the same accepted input.
            await worker.enqueue_foreground_recovery({"input": item.input_id, "calls": ["two"]}).wait()
        if finish_attempt:
            await worker.enqueue_finish_recovery_attempt(item.input_id, "合成收尾").wait()
        after = await worker.load_recovery_view()
        expected = RecoveryAttempt(item.input_id, "finished", "合成收尾") if finish_attempt else RecoveryAttempt(item.input_id, "claimed")
        assert after.recovery_attempt == expected
        if merge_file:
            record, = after.tool_records
            assert record.state == "outcome_unknown"
            assert record.file_merge == FileMergeIntent(item.input_id, before.owner.owner_epoch, "3" * 64, "4" * 64)
        else:
            assert after.tool_records == before.tool_records
    finally:
        await store.close()

    _, store = await open_conversation(resume=True)
    try:
        worker = store.worker
        assert not await worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        reopened = await worker.load_recovery_view()
        assert reopened.recovery_attempt == after.recovery_attempt
        if merge_file:
            assert reopened.tool_records == after.tool_records
            try:
                await worker.enqueue_file_observation(ref, evidence, {**merged, "currentSha256": "5" * 64}).wait()
            except StoreError:
                pass
            else:
                raise AssertionError("不能登记与合并意图不匹配的内容")
            await worker.enqueue_file_observation(ref, evidence, merged).wait()
            settled, = (await worker.load_recovery_view()).tool_records
            assert settled.state == "result_committed" and "原调用回执缺失" in settled.result
            assert settled.file_merge == reopened.tool_records[0].file_merge
            await worker.enqueue_file_observation(ref, evidence, observed).wait()
            reverted, = (await worker.load_recovery_view()).tool_records
            assert reverted.state == "outcome_unknown" and reverted.result is None
            assert reverted.file_merge == settled.file_merge
        try:
            await store.worker.enqueue_finish_recovery_attempt(item.input_id, "覆盖旧收尾").wait()
        except StoreError:
            pass
        else:
            raise AssertionError("后续 owner 不能改写已保存摘要")
    finally:
        await store.close()

asyncio.run(scenario())
'''
    archive = Path(__file__).parent / "fixtures/sqlite-dll-win-x64-3540100.zip"
    result = subprocess.run(
        [sys.executable, "-I", "-X", "utf8", "-c", code, str(tmp_path), str(archive.resolve()),
         str(Path(ruocun.__file__).parent.parent), str(finish_attempt), str(merge_file)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
