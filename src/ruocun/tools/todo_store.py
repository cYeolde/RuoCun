"""为工具和界面提供共用的任务清单文本格式。"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

ICON = {"pending": "☐", "in_progress": "▶", "completed": "☑"}
_STATUS_BY_ICON = {icon: status for status, icon in ICON.items()}


def formatTodos(todos: list[dict[str, str]]) -> str:
    return "\n".join(f"{ICON[todo['status']]} {todo.get('activeForm', todo['content'])}" for todo in todos)


def _validTodos(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(todo, dict) and isinstance(todo.get("content"), str)
        and isinstance(todo.get("status"), str) and todo["status"] in ICON
        and ("activeForm" not in todo or isinstance(todo["activeForm"], str))
        for todo in value
    )


def restoreTodos(messages: list[dict[str, Any]]) -> list[dict[str, str]]:
    """从已确认的置顶快照和工具回包恢复待办，不采纳未执行的调用。"""
    current: list[dict[str, str]] = []
    calls: dict[str, str] = {}
    for message in messages:
        if (message.get("role") == "system"
                and str(message.get("content", "")).startswith("[当前任务清单]\n")):
            if _validTodos(message.get("todoItems")):
                current = deepcopy(message["todoItems"])
            else:
                # 旧检查点只有展示文字；按显示项保守恢复，以免漏项被静默删除。
                lines = message["content"].partition("\n")[2].splitlines()
                recovered = [
                    {"content": line[2:], "status": _STATUS_BY_ICON[line[0]]}
                    for line in lines if len(line) >= 3 and line[0] in _STATUS_BY_ICON
                    and line[1] == " "
                ]
                if recovered and len(recovered) == len(lines):
                    current = recovered
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or ():
                function = call.get("function", {})
                if function.get("name") == "TodoWrite" and isinstance(call.get("id"), str):
                    calls[call["id"]] = function.get("arguments", "")
        if (message.get("role") == "tool" and message.get("tool_call_id") in calls
                and isinstance(message.get("content"), str)):
            try:
                todos = json.loads(calls[message["tool_call_id"]])["todos"]
            except (ValueError, TypeError, KeyError):
                continue
            if _validTodos(todos):
                expected = formatTodos(todos) if todos else "(任务清单已清空)"
                result = message["content"]
                if result != expected and not result.startswith(expected + "\n"):
                    continue
                current = deepcopy(todos)
    return current
