"""Record adoption separately; derive verification status from trusted tool receipts."""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

from ..memory.policy import memoryViews
from ..memory.store import MemoryStore
from ..memory.validate import hashMemorySource, validateMemory
from ..platform.file_contract import AtomicFileError
from .schema import objectSchema
from .types import Tool, ToolContext


def makeMemoryFeedbackTool(store: MemoryStore) -> Tool:
    bound_store = store
    async def feedback(args: dict[str, Any], ctx: ToolContext) -> str:
        store = ctx.memoryStore or bound_store.forWorkspace(Path(ctx.cwd or ctx.workspaceRoot))
        if ctx.memoryEvidence is None:
            return "未验证：当前执行未绑定可信会话证据。"
        matches = [view.entry for view in await memoryViews(store, historical=True)
                   if view.entry.memory.status == "active"
                   if args["memory"] == f"{view.entry.scope}/{view.entry.memory.name}"]
        if len(matches) != 1:
            return "未验证：请给出当前可用的唯一 scope/name。"
        entry = matches[0]
        context = ctx.memoryEvidence()
        event = args["action"]
        # Stable full user-message hashes come from Runtime, never from model arguments.
        users = context.get("users", [])
        task = users[-1].get("task", users[-1]["id"]) if users else ""
        proof: dict[str, Any] = {"task": task}
        reference = context["turn"]
        if event == "verify":
            reference = args.get("tool_call_id", "")
            check = next((item for item in context.get("checks", [])
                          if item.get("tool_call_id") == reference and item["kind"] == "validation"), None)
            sources = {item.path for item in entry.memory.fingerprints}
            if entry.memory.source not in {None, "user_stated", "inferred"}:
                sources.add(entry.memory.source)
            snapshots = context.get("snapshots", {}).get(reference, {})
            current = {path: await hashMemorySource(store.cwd, path) for path in sources}
            # Later file edits invalidate the receipt, even if a model says done.
            last_edit = max((item.get("position", 0) for item in context.get("checks", [])
                             if item.get("tool") in {"Write", "Edit"}), default=0)
            if (check is None or not sources or check["position"] < last_edit
                    or any(not digest or snapshots.get(path) != digest for path, digest in current.items())):
                event = "unverified"
                proof = {"reason": "缺少本轮配对结果、来源快照，或验证后已有相关修改"}
            else:
                event = "passed" if check.get("passed") else "failed"
                proof = {"tool_call_id": reference, "command": check["command"],
                         "message": check.get("message_ref", check["id"]), "files": current,
                         "task": task,
                         "meaning": "该版本上的指定检查退出结果，不证明全部业务覆盖"}
                same_contract = bool(task and task not in entry.memory.originTasks
                                     and check["command"] in entry.memory.verification
                                     and await validateMemory(entry.memory, store.cwd, store.today()) == "ok")
                # Environment failures cannot refute a lesson; only an actual failed assertion
                # in the stored check contract quarantines it for review.
                assertion_failed = bool(re.search(r"\bAssertionError\b|assertion failed|^\s*E\s+assert\s+",
                                                 check.get("text", ""), re.I | re.M))
                proof["learning_support"] = same_contract and event == "passed"
                proof["counterexample"] = same_contract and event == "failed" and assertion_failed
        await store.recordEvent(entry, event, session=context["session"], reference=reference, evidence=proof)
        if ctx.memoryChanged:
            ctx.memoryChanged()
        stage = await store.learningState(entry)
        candidate = None
        draft_error = ""
        if stage == "validated":
            from ..skills.evolution import offerExperience
            try:
                candidate = await offerExperience(store, entry)
            except (OSError, sqlite3.Error, AtomicFileError):
                draft_error = " 经验事件已记录；技能草稿存储未确认，请核对候选库；本步骤没有发布技能。"
        draft = f" 技能候选={candidate}；待独立验收，尚未发布。" if candidate else ""
        return f"已记录 {event}；经验状态={stage}。晋级需采用记录及两个不同后续任务的指定检查通过，不以召回或模型自述晋级。{draft}{draft_error}"

    return Tool(name="MemoryFeedback", description="登记经验采用/不适用；verify 根据本轮真实工具回执和源码快照判断通过、失败或未验证。",
                capability="plan", persistentEffect=True, handler=feedback, schema=objectSchema({
                    "memory": {"type": "string", "description": "scope/name"},
                    "action": {"type": "string", "enum": ["adopted", "not_applicable", "unverified", "verify"]},
                    "tool_call_id": {"type": "string", "description": "verify 引用本轮已完成的验证工具 ID"}},
                    ["memory", "action"]))
