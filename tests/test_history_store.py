from test_deepseek_compaction_archive import _run


def test_history_range_and_workspace_withdrawal_survive_reimport(tmp_path):
    _run(tmp_path, r'''
import hashlib, os
from ruocun.memory.history_store import HistoryStore
from ruocun.memory.project_store import ProjectMemory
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
    assert [row.text for row in source.rows() if row.role == 'user'] == ['/diagnose']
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
    reader.save_vectors(a, 'fixture', {ref: [1.0]}, cloud=False)
    assert reader.read_vectors(a, 'fixture', [ref]) == {ref: [1.0]}
    assert source.revoke(b)
    assert reader.read(ref) is None
    assert reader.read_vectors(a, 'fixture', [ref]) == {}
    assert source.forget(ref)
    assert source.grant(b)
    reader.save_vectors(a, 'fixture', {ref: [1.0]}, cloud=False)
    assert reader.read_vectors(a, 'fixture', [ref]) == {}
    assert reader.read(excerpt.ref) is None
    await conversation.close()
    source = HistoryStore(ProjectMemory(account, a))
    assert source.backfill(runtime).added == 0
    assert [row.text for row in source.rows() if row.role == 'tool'] == ['first\n', '\nlast']
    assert source.forget_session('original')
    assert source.backfill(runtime).added == 0
    assert source.rows() == ()

asyncio.run(scenario())
''')
