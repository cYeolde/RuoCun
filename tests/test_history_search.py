"""Cross-check working-history evidence with the pinned InsightMem oracle."""

from test_deepseek_compaction_archive import _run


def test_history_returns_long_log_and_code_evidence_with_original_offsets(tmp_path):
    _run(tmp_path, r'''
import hashlib, json, os
from ruocun.memory.history_search import search_history
from ruocun.memory.history_store import HistoryStore
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.project_vectors import configureVectors
from ruocun.platform.windows.durable_file import ensure_private_dir
from ruocun.session.conversation import Conversation
from ruocun.session.session import Session

async def run():
    project = ProjectMemory(root/'account', root)
    store = HistoryStore(project)
    store.enable()
    workspace_id = hashlib.sha256(os.path.normcase(str(root.resolve())).encode()).hexdigest()[:20]
    base = project.user_root/'sessions'/workspace_id
    ensure_private_dir(base.parent)
    ensure_private_dir(base)
    session = Session('system', 'synthetic', env={})
    conversation = await Conversation.open(base/'original','original',root,runtime,session,'',resume=False)
    ticket = await conversation.queue_user(session, 'Review the pagination regression.')
    await conversation.consume_user(session, ticket.input_id)
    runlog = (
        ('running scenario row key unchanged at checkpoint\n' * 70)
        + 'case regression expected cursor=51, got 50\n'
        + ('running scenario row key unchanged at checkpoint\n' * 70)
    )
    calls = [
        {'role':'assistant','tool_calls':[{'id':'check','type':'function','function':{
            'name':'Bash','arguments':json.dumps({'command':'pytest tests/test_cursor.py'})}}]},
        {'role':'tool','tool_call_id':'check','content':runlog},
        {'role':'assistant','content':'src/code/CursorStore.py calls recoverPageCursor after restart.'},
        {'role':'assistant','content':'Now let me check the implementation.'},
        {'role':'assistant','content':'src/code/CursorStore.py calls recoverPageCursor after restart.'},
    ]
    await conversation.replace_context(session, [*session.messages,*calls])
    await conversation.close()
    store.backfill(runtime)
    log = await search_history(project, 'expected cursor=51, got 50', limit=1)
    assert len(log) == 1 and log[0].role == 'tool' and 'expected cursor=51, got 50' in log[0].text, log
    assert log[0].text == runlog[log[0].start:log[0].end] and log[0].start > 0
    code = await search_history(project, 'recoverPageCursor', limit=2)
    assert code[0].text == calls[2]["content"], code
    assert sum(hit.text == calls[2]["content"] for hit in code) == 1, code
    process_only = await search_history(project, 'implementation', limit=2)
    assert all(hit.text != calls[3]['content'] for hit in process_only), process_only

    vectors = root / "offline.vec"
    configureVectors(project, 'local', model=str(vectors), allow_history=True)
    assert not await search_history(project, '断层', limit=1)
    vectors.write_text("2 2\nrecoverpagecursor 1 0\n断层 1 0\n", encoding='utf-8')
    dense = await search_history(project, '断层', limit=1)
    assert len(dense) == 1 and dense[0].text == calls[2]['content'], dense

asyncio.run(run())
''')
