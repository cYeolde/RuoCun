"""Persist the one automatic recovery attempt before admitting it."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform != "win32", reason="requires the controlled Windows SQLite runtime")
@pytest.mark.parametrize("finish_attempt", [False, True])
def test_recovery_attempt_survives_reopen(tmp_path, finish_attempt):
    import ruocun

    code = r'''
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[3])
from ruocun.session.contract import RecoveryAttempt, StoreError
from ruocun.session.conversation import Conversation
from ruocun.session.runtime import verify_controlled_runtime, verify_official_archive
from ruocun.session.session import Session

root = Path(sys.argv[1])
runtime = verify_controlled_runtime(verify_official_archive(Path(sys.argv[2]), root / "dll"))
finish_attempt = sys.argv[4] == "True"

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
        await store.intent("one", "Write", '{"path":"sample.txt","content":"sample"}', True)
    finally:
        await store.close()

    session, store = await open_conversation(resume=True)
    try:
        worker = store.worker
        before = await worker.load_recovery_view()
        assert before.tool_records[0].state == "outcome_unknown"
        assert before.recovery_attempt is None
        assert not await worker.enqueue_claim_recovery_attempt("unrelated-input").wait()
        assert await worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        assert not await worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        assert (await worker.load_recovery_view()).recovery_attempt == RecoveryAttempt(item.input_id, "claimed")
        # Moving to another tool batch still belongs to the same accepted input.
        await worker.enqueue_foreground_recovery({"input": item.input_id, "calls": ["two"]}).wait()
        if finish_attempt:
            await worker.enqueue_finish_recovery_attempt(item.input_id, "合成收尾").wait()
        after = await worker.load_recovery_view()
        expected = RecoveryAttempt(item.input_id, "finished", "合成收尾") if finish_attempt else RecoveryAttempt(item.input_id, "claimed")
        assert after.recovery_attempt == expected
        assert after.tool_records == before.tool_records
    finally:
        await store.close()

    _, store = await open_conversation(resume=True)
    try:
        assert not await store.worker.enqueue_claim_recovery_attempt(item.input_id).wait()
        assert (await store.worker.load_recovery_view()).recovery_attempt == after.recovery_attempt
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
         str(Path(ruocun.__file__).parent.parent), str(finish_attempt)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
