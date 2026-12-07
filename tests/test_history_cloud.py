"""Observe the actual destination and payload of history embedding requests."""

import sys

import pytest
from test_deepseek_compaction_archive import _run

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="controlled Windows SQLite")


def test_history_cloud_sends_only_source_opted_in_material(tmp_path):
    _run(tmp_path, r'''
import hashlib, json, os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from ruocun.config.compat import DEFAULT_COMPATIBILITY
from ruocun.memory.history_search import search_history
from ruocun.memory.history_store import HistoryStore
from ruocun.memory.history_vectors import set_history_cloud
from ruocun.memory.project_store import ProjectMemory
from ruocun.memory.project_vectors import configureVectors
from ruocun.memory.store import MemoryStore
from ruocun.platform.windows.durable_file import ensure_private_dir
from ruocun.session.conversation import Conversation
from ruocun.session.session import Session
from ruocun.tools.memory_read import makeMemoryReadTool
from ruocun.tools.types import ToolContext


@contextmanager
def embeddings_endpoint():
    posted = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posted.append(request)
            result = json.dumps({"data": [
                {"index": index, "embedding": [1.0, 0.0]}
                for index in range(len(request["input"]))
            ]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/embeddings", posted
        finally:
            server.shutdown()
            worker.join()


async def archive(project, body):
    workspace_id = hashlib.sha256(os.path.normcase(str(project.cwd)).encode()).hexdigest()[:20]
    base = project.user_root / "sessions" / workspace_id
    ensure_private_dir(base.parent)
    ensure_private_dir(base)
    session = Session("system", "synthetic", env={})
    conversation = await Conversation.open(
        base / "original", "original", project.cwd, runtime, session, "", resume=False,
    )
    try:
        request = await conversation.queue_user(session, "Record the diagnostic result.")
        await conversation.consume_user(session, request.input_id)
        await conversation.replace_context(session, [*session.messages, {"role": "assistant", "content": body}])
    finally:
        await conversation.close()
    assert HistoryStore(project).backfill(runtime).added == 2


async def scenario():
    account = root / "account"
    source_dir, reader_dir = root / "source", root / "reader"
    source_dir.mkdir()
    reader_dir.mkdir()
    a = ProjectMemory(account, source_dir)
    b = ProjectMemory(account, reader_dir)
    for project in (a, b):
        project.enable()
        assert HistoryStore(project).enable()
    source_body = "A cloud canary. Pagination failed with expected cursor=51, got 50."
    reader_body = "B cloud canary. Rendering failed with expected palette=4, got 3."
    await archive(a, source_body)
    await archive(b, reader_body)

    async def find_source(caller, *, source=None):
        hits = await search_history(caller, "expected cursor=51", source=source, limit=1)
        assert len(hits) == 1 and hits[0].workspace == a.cwd and hits[0].text == source_body, hits

    with embeddings_endpoint() as (url_a, posted_a), embeddings_endpoint() as (url_b, posted_b):
        configureVectors(a, "remote", model="source-provider", endpoint=url_a)
        configureVectors(b, "remote", model="reader-provider", endpoint=url_b)

        await find_source(a)
        assert not posted_a and not posted_b
        assert HistoryStore(a).grant(b.cwd)
        set_history_cloud(b, True)
        await find_source(b, source=a.cwd)
        assert not posted_a and not posted_b

        # Verify that B's distinct endpoint works and can receive B's own authorized text.
        await search_history(b, "expected palette=4", limit=1)
        assert any(reader_body in request["input"] for request in posted_b)
        initial_b = len(posted_b)

        source_hit = (await search_history(b, "expected cursor=51", source=a.cwd, limit=1))[0]
        assert b.capture(reader_body, source_id="synthetic/b", kind="observation")
        tool = makeMemoryReadTool(MemoryStore(b.cwd, account, DEFAULT_COMPATIBILITY), b)
        ctx = ToolContext(workspaceRoot=str(b.cwd), historySourceRefs=(source_hit.ref,))
        for mode in ("history", "project"):
            await tool.handler({"mode": mode, "query": source_body}, ctx)
        assert not posted_a and len(posted_b) == initial_b

        set_history_cloud(a, True)
        await find_source(b, source=a.cwd)
        assert not posted_a and len(posted_b) == initial_b
        await find_source(a)
        assert any(source_body in request["input"] for request in posted_a)
        assert any(request["input"] == ["expected cursor=51"] for request in posted_a)
        assert all(request["model"] == "source-provider" for request in posted_a)
        assert all(source_body not in request["input"] for request in posted_b)

        initial_a = len(posted_a)
        set_history_cloud(a, False)
        await find_source(a)
        await find_source(b, source=a.cwd)
        assert len(posted_a) == initial_a and len(posted_b) == initial_b

asyncio.run(scenario())
''')
