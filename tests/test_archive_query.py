"""Exercise discovery, complete call-group pages, bounds and scope separation."""
import asyncio
import json
import sqlite3

from ruocun.session.archive import save_projection
from ruocun.session.archive_query import query_archive
from ruocun.session.contract import ArchiveDerivation, ArchiveRewrite, StoreError
from ruocun.tools.archive_read import makeArchiveReadTool
from ruocun.tools.types import ToolContext, ToolRejected


def database():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, json TEXT NOT NULL)")
    return con


def fixture(con, *, huge=False, missing=False):
    original = [
        {"role": "user", "content": "验证码过期不能登录"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": key, "function": {"name": "Bash", "arguments": "{}"}} for key in ("smoke", "expiry")]},
        {"role": "tool", "tool_call_id": "smoke", "content": "检查通过"},
    ]
    if not missing:
        original.append({"role": "tool", "tool_call_id": "expiry", "content": "过期验证码检查通过" + ("x" * 18000 if huge else "")})
    save_projection(con, "session", "main", original)
    summary = [{"role": "system", "content": "摘要"}]
    save_projection(con, "session", "main", summary, ArchiveRewrite(
        "compact", tuple(original), (None,),
        (ArchiveDerivation("summary-expiry", "summary", 0, tuple(range(len(original)))),)))
    return original


def test_search_then_group_reads_both_calls_without_splitting():
    with database() as con:
        original = fixture(con)
        found = query_archive(con, "session", "main", {"action": "search", "query": "过期验证码检查通过"})
        assert len(found["items"]) == 1
        raw_id = found["items"][0]["id"]
        group = query_archive(con, "session", "main", {"action": "groups", "id": raw_id, "limit": 1})
        assert [entry["message"] for entry in group["items"][0]["messages"]] == original[1:]
        assert group["items"][0]["complete"] is True
        first = query_archive(con, "session", "main", {"action": "groups", "id": "summary-expiry", "limit": 1})
        second = query_archive(con, "session", "main", {"action": "groups", "id": "summary-expiry", "limit": 1, "offset": first["next_offset"]})
        assert first["items"][0]["messages"][0]["message"] == original[0]
        assert len(second["items"][0]["messages"]) == 3
        assert second["next_offset"] is None
        save_projection(con, "session", "child", [{"role": "user", "content": "child only"}])
        child = query_archive(con, "session", "child", {"action": "search", "query": "过期验证码"})
        assert child["items"] == []
        try:
            query_archive(con, "session", "child", {"action": "groups", "id": raw_id})
        except StoreError:
            pass
        else:
            raise AssertionError("parent scope leaked to child")
        try:
            query_archive(con, "session", "main", {"action": "list", "limit": 21})
        except StoreError:
            pass
        else:
            raise AssertionError("unbounded page accepted")


def test_oversized_and_missing_results_are_explicit():
    with database() as con:
        fixture(con, huge=True)
        page = query_archive(con, "session", "main", {"action": "groups", "id": "summary-expiry"})
        assert page["items"][1]["oversized"] is True
        assert page["items"][1]["archive_ids"]
        assert len(json.dumps(page, ensure_ascii=False)) <= 16000
    with database() as con:
        fixture(con, missing=True)
        page = query_archive(con, "session", "main", {"action": "groups", "id": "summary-expiry"})
        assert page["items"][1]["complete"] is False
        assert page["items"][1]["missing_call_ids"] == ["expiry"]


def test_search_scan_continues_after_empty_page_and_keeps_duplicate_events():
    with database() as con:
        messages = [{"role": "user", "content": "same"} for _ in range(101)]
        messages.append({"role": "user", "content": "needle"})
        save_projection(con, "session", "main", messages)
        first = query_archive(con, "session", "main", {"action": "search", "query": "needle"})
        assert first["items"] == [] and first["next_offset"] == 100
        second = query_archive(con, "session", "main", {"action": "search", "query": "needle", "offset": 100})
        assert len(second["items"]) == 1 and second["next_offset"] is None
        same = query_archive(con, "session", "main", {"action": "search", "query": "same", "limit": 2})
        assert same["items"][0]["id"] != same["items"][1]["id"]


def test_query_tool_requires_separate_bound_authority_and_retains_text_mode():
    async def scenario():
        tool = makeArchiveReadTool()
        async def read(_identity, _offset, _limit):
            return {"text": "legacy"}
        ctx = ToolContext("workspace", archiveRead=read)
        assert json.loads(await tool.handler({"id": "record"}, ctx))["text"] == "legacy"
        try:
            await tool.handler({"action": "list"}, ctx)
        except ToolRejected:
            pass
        else:
            raise AssertionError("unbound query allowed")
        async def query(request):
            return {"action": request["action"], "scope": "bound-child"}
        ctx.archiveQuery = query
        assert json.loads(await tool.handler({"action": "list"}, ctx))["scope"] == "bound-child"
    asyncio.run(scenario())
