"""校验 TodoWrite 的整份清单，默认拒绝遗漏未完成事项。"""

from __future__ import annotations

import json
from collections import Counter
from copy import deepcopy
from importlib.resources import files
from typing import Any

from .schema import objectSchema
from .todo_store import formatTodos
from .types import Tool, ToolContext, ToolRejected

_METADATA = json.loads(files("ruocun.tools").joinpath("resources/todo-write.json").read_text("utf-8"))


async def _todo(args: dict[str, Any], ctx: ToolContext) -> str:
    todos = args["todos"]
    unfinished = Counter(todo["content"] for todo in ctx.todos
                         if todo["status"] in {"pending", "in_progress"})
    submitted = Counter(todo["content"] for todo in todos)
    missing = list((unfinished - submitted).elements())
    if missing and not args.get("discard_unlisted", False):
        preview = "、".join(missing[:3]) + ("等" if len(missing) > 3 else "")
        raise ToolRejected(
            f"本次清单遗漏未完成事项：{preview}。请提交包含它们的完整清单；"
            "确实要删除时显式设置 discard_unlisted=true。"
        )
    count = sum(todo["status"] == "in_progress" for todo in todos)
    if count > 1:
        raise ToolRejected(f"同一时刻最多一个 in_progress,当前有 {count} 个")
    ctx.todos = deepcopy(todos)
    if not todos:
        return "(任务清单已清空)"
    out = formatTodos(todos)
    if len(todos) >= 3 and all(todo["status"] == "completed" for todo in todos):
        out += ("\n\n（所有待办已标为完成。交付前回到用户的原始要求，逐条检查实际证据。"
                "涉及实质改动时，安排 verify 子代理独立核验。）")
    return out


todoWriteTool = Tool(
    name="TodoWrite", description=_METADATA["description"], descriptionEn=_METADATA["descriptionEn"],
    schema=objectSchema({"todos": {"type": "array", "description": "更新后的完整任务列表；默认不能漏掉未完成事项", "items": objectSchema({
        "content": {"type": "string", "description": "祈使式描述,如 'Run tests'"},
        "status": {"type": "string", "enum": ["pending", "in_progress", "completed"]},
        "activeForm": {"type": "string", "description": "进行式描述(参考),如 'Running tests';省略时用 content"},
    }, ["content", "status"]) },
        "discard_unlisted": {"type": "boolean", "description": "确认有意从清单删除未列出的未完成事项；默认 false"},
    }, ["todos"]), capability="plan", handler=_todo,
)
