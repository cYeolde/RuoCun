import sys

import pytest
from test_deepseek_compaction_archive import _run

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="controlled Windows SQLite")


def test_history_range_and_workspace_withdrawal_survive_reimport(tmp_path):
    _run(tmp_path, r'''
import hashlib, os
from ruocun.memory.history_store import HistoryStore
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.project_vectors import configureVectors
from ruocun.platform.windows.durable_file import ensure_private_dir
from ruocun.session.conversation import Conversation
from ruocun.session.session import Session

async def scenario():
    a, b = root/'a', root/'b'
    a.mkdir()
    b.mkdir()
    account = root/'account'
    account.mkdir()
    source = HistoryStore(ProjectMemory(account, a))
    reader = HistoryStore(ProjectMemory(account, b))
    base = account/'sessions'/hashlib.sha256(os.path.normcase(str(a.resolve())).encode()).hexdigest()[:20]
    ensure_private_dir(base.parent)
    ensure_private_dir(base)
    session = Session('system', 'synthetic', env={})
    conversation = await Conversation.open(base/'original','original',a,runtime,session,'',resume=False)
    old = await conversation.queue_user(session, '会话里已保存的旧记录')
    await conversation.consume_user(session, old.input_id)
    await asyncio.sleep(.025)
    assert source.enable()
    assert not source.enable()
    new = await conversation.queue_user(session, '/diagnose', model_content='内部展开文本')
    await conversation.consume_user(session, new.input_id)
    body = 'first\nexpected cursor=51, got 50\nlast'
    pair = [
        {'role':'assistant','reasoningContent':'仅内部推理', 'tool_calls':[{'id':'check','type':'function',
            'function':{'name':'Bash','arguments':'{"command":"pytest cursor.py"}'}}]},
        {'role':'tool','tool_call_id':'check','content':body},
    ]
    await conversation.replace_context(session, [*session.messages,*pair])
    assert source.capture(runtime, 'original').added == 3
    assert source.capture(runtime, 'original').existing == 0
    assert [row.text for row in source.rows() if row.role == 'user'] == ['/diagnose']
    assert [row.kind for row in source.rows() if row.role == 'assistant'] == ['tool_call']
    assert all('仅内部推理' not in row.text and '内部展开文本' not in row.text for row in source.rows())
    assert source.backfill(runtime, ['original']).added == 1
    assert source.backfill(runtime, ['original']).existing == 4
    assert reader.rows(a) == ()
    assert source.grant(b)
    result = next(row for row in reader.rows(a) if row.role == 'tool')
    start, end = body.index('expected'), body.index('\nlast')
    ref = reader.reference(result, start, end)
    excerpt = reader.read(ref, context=12)
    assert excerpt.text == body
    assert (excerpt.match_start, excerpt.match_end) == (start, end)
    review = {'role':'assistant','content':'分页诊断的本地结论', 'ruocun_history_refs': [[ref, '1']]}
    await conversation.replace_context(session, [*session.messages,review])
    assert source.capture(runtime, 'original').added == 1
    derived = next(row for row in source.rows() if row.text == review['content'])
    derived_ref = source.reference(derived)
    followup = {'role':'assistant','content':'记录该诊断结论的进一步检查', 'ruocun_history_refs': [[derived_ref, '1']]}
    await conversation.replace_context(session, [*session.messages,followup])
    assert source.capture(runtime, 'original').added == 1
    later = next(row for row in source.rows() if row.text == followup['content'])
    later_ref = source.reference(later)
    assert reader.read(later_ref).text == followup['content']
    reader.save_vectors(a, 'fixture', {ref: [1.0]}, cloud=False)
    assert reader.read_vectors(a, 'fixture', [ref]) == {ref: [1.0]}
    source.project.enable()
    configureVectors(source.project, 'remote', model='synthetic-a', endpoint='http://localhost:8020/embeddings')
    assert not reader.cloud_allowed(a)
    assert source.set_cloud_allowed(True)
    assert reader.cloud_allowed(a)
    configureVectors(source.project, 'remote', model='synthetic-b', endpoint='http://localhost:8021/embeddings')
    assert not reader.cloud_allowed(a)
    reader.save_vectors(a, 'cloud-fixture', {ref: [1.0]}, cloud=True)
    assert reader.read_vectors(a, 'cloud-fixture', [ref]) == {}
    assert source.revoke(b)
    assert reader.read(ref) is None
    assert reader.read_vectors(a, 'fixture', [ref]) == {}
    assert source.forget(ref)
    assert source.grant(b)
    reader.save_vectors(a, 'fixture', {ref: [1.0]}, cloud=False)
    assert reader.read_vectors(a, 'fixture', [ref]) == {}
    assert reader.read(excerpt.ref) is None
    assert reader.read(derived_ref) is None
    assert reader.read(later_ref) is None
    await conversation.close()
    source = HistoryStore(ProjectMemory(account, a))
    assert source.backfill(runtime).added == 0
    assert [row.text for row in source.rows() if row.role == 'tool'] == ['first\n', '\nlast']
    old = next(row for row in source.rows() if row.text == '会话里已保存的旧记录')
    old_ref = source.reference(old)
    version = source.project.capture(old.text, source_id=f'original/main/{old.message_id[:-2]}', kind='rule')
    assert version and source.project.correct(version, '更正后的项目规则')
    assert not source.permits(old_ref)
    assert source.permits(old_ref, historical=True)
    assert source.read(old_ref).superseded_by.startswith(f'{version} v2')
    assert source.forget(excerpt.ref)
    assert all(row.role != 'tool' for row in source.rows())
    assert source.forget_session('original')
    assert source.backfill(runtime).added == 0
    assert source.rows() == ()
    a.rename(root/'a-retired')
    a.mkdir()
    replacement = HistoryStore(ProjectMemory(account, a))
    assert replacement.enable()
    assert replacement.backfill(runtime).added == 0
    new_session = Session('system', 'synthetic', env={})
    new_conversation = await Conversation.open(base/'fresh', 'fresh', a, runtime, new_session, '', resume=False)
    note = await new_conversation.queue_user(new_session, '替换目录的独立归档')
    await new_conversation.consume_user(new_session, note.input_id)
    await new_conversation.close()
    assert replacement.backfill(runtime).added == 1
    assert [row.text for row in replacement.rows()] == ['替换目录的独立归档']

asyncio.run(scenario())
''')
