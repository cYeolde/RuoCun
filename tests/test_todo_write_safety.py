"""A partial checklist must not silently erase unfinished work."""

import asyncio
import copy
import json

import pytest

from ruocun.agent.compact import buildCompaction
from ruocun.client.client import buildWireMessages
from ruocun.tools.todo_store import formatTodos, restoreTodos
from ruocun.tools.todo_write import _todo, todoWriteTool
from ruocun.tools.types import ToolContext, ToolRejected


def test_todo_write_rejects_omitted_unfinished_items_and_keeps_old_list():
    original = [
        {"content": "找文件", "status": "in_progress"},
        {"content": "改价格", "status": "pending"},
        {"content": "验收价格", "status": "pending"},
    ]
    ctx = ToolContext("workspace", todos=copy.deepcopy(original))

    with pytest.raises(ToolRejected, match="改价格"):
        asyncio.run(_todo({"todos": [{"content": "找文件", "status": "completed"}]}, ctx))
    assert ctx.todos == original

    complete = [
        {"content": "找文件", "status": "completed"},
        {"content": "改价格", "status": "in_progress"},
        {"content": "验收价格", "status": "pending"},
    ]
    asyncio.run(_todo({"todos": complete}, ctx))
    assert ctx.todos == complete

    with pytest.raises(ToolRejected, match="验收价格"):
        asyncio.run(_todo({"todos": []}, ctx))
    assert ctx.todos == complete

    asyncio.run(_todo({"todos": [], "discard_unlisted": True}, ctx))
    assert ctx.todos == []
    assert "discard_unlisted" in todoWriteTool.schema["properties"]


def test_todo_write_still_rejects_two_items_in_progress():
    original = [{"content": "改价格", "status": "pending"},
                {"content": "验收价格", "status": "pending"}]
    ctx = ToolContext("workspace", todos=copy.deepcopy(original))
    with pytest.raises(ToolRejected, match="最多一个 in_progress"):
        asyncio.run(_todo({"todos": [
            {"content": "改价格", "status": "in_progress"},
            {"content": "验收价格", "status": "in_progress"},
        ]}, ctx))
    assert ctx.todos == original


def test_compacted_todos_restore_without_sending_internal_metadata_to_model():
    todos = [{"content": "找文件", "status": "completed"},
             {"content": "改价格", "status": "pending"}]

    async def summarize(_messages):
        return "旧对话摘要"

    messages = [{"role": "system", "content": "规则"},
                {"role": "user", "content": "旧材料" * 500},
                {"role": "assistant", "content": "旧回答" * 500},
                {"role": "user", "content": "继续"}]
    candidate = asyncio.run(buildCompaction(
        messages, {"summarize": summarize, "retainTokens": 0},
        "☑ 找文件\n☐ 改价格", todos))
    pin = next(item for item in candidate.messages
               if str(item.get("content", "")).startswith("[当前任务清单]"))
    assert pin["todoItems"] == todos
    assert restoreTodos(candidate.messages) == todos
    assert "todoItems" not in buildWireMessages(candidate.messages)[-1]

    failed = {"role": "tool", "tool_call_id": "t2", "content": "Error: 本次清单遗漏未完成事项"}
    attempted = {"role": "assistant", "tool_calls": [{
        "id": "t2", "function": {"name": "TodoWrite", "arguments": '{"todos":[]}'}}]}
    assert restoreTodos([*candidate.messages, attempted, failed]) == todos
    refused = {"role": "tool", "tool_call_id": "t2", "content": "[操作被拒绝] 工具未执行"}
    assert restoreTodos([*candidate.messages, attempted, refused]) == todos

    updated = [{"content": "找文件", "status": "completed"},
               {"content": "改价格", "status": "in_progress"}]
    confirmed = {"role": "assistant", "tool_calls": [{
        "id": "t3", "function": {"name": "TodoWrite",
                               "arguments": json.dumps({"todos": updated}, ensure_ascii=False)}}]}
    result = {"role": "tool", "tool_call_id": "t3", "content": formatTodos(updated)}
    assert restoreTodos([*candidate.messages, confirmed, result]) == updated

    old_pin = {"role": "system", "content": "[当前任务清单]\n☑ 找文件\n☐ 改价格"}
    assert restoreTodos([old_pin]) == todos
