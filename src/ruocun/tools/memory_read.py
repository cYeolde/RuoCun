"""从当前执行明确绑定的记忆库读取内容，按精确名称或关键词返回相关记忆。"""

from __future__ import annotations

import json
from importlib.resources import files
from pathlib import Path
from typing import Any

from ..memory.budget import fitsMemoryBudget
from ..memory.policy import memoryViews
from ..memory.retrieval import _terms
from ..memory.store import MemoryStore
from .schema import objectSchema
from .types import Tool, ToolContext

_TEXT: dict[str, Any] = json.loads(files("ruocun.tools").joinpath("resources/memory-read.json").read_text("utf-8"))


def makeMemoryReadTool(store: MemoryStore) -> Tool:
    bound_store = store
    async def read(args: dict[str, Any], ctx: ToolContext) -> str:
        store = ctx.memoryStore or bound_store.forWorkspace(Path(ctx.cwd or ctx.workspaceRoot))
        query = args["query"].strip()
        views = await memoryViews(store, historical=args.get("historical", False))
        if scope := args.get("scope"):
            views = [view for view in views if view.entry.scope == scope]
        exact = [view for view in views if query in (view.entry.memory.name, view.entry.memory.title,
                 f"{view.entry.scope}/{view.entry.memory.name}")]
        terms = _terms(query)
        hits = exact or [view for view in views if terms and terms <= _terms(
            f"{view.entry.memory.name} {view.entry.memory.title or ''} {view.entry.memory.text}")]
        if not hits:
            return "(未找到当前范围内可用记忆；历史审计可显式使用 historical)"
        if len(hits) != 1:
            output = "\n".join(f"- {view.entry.scope}/{view.entry.memory.name} · {view.verdict} · "
                               f"{(view.entry.memory.title or view.entry.memory.name)[:96]}"
                               for view in hits[:args.get("limit", 6)])
        else:
            view = hits[0]
            item = view.entry.memory
            stats = await store.statistics(view.entry)
            output = (f"[{view.entry.scope}/{item.name} · rev={item.revision} · digest={view.entry.contentDigest} · {view.verdict} · {item.trust} · {view.stage}]\n"
                      f"适用条件: {item.applicability or '未声明，使用前核对'}\n"
                      f"来源: {item.source or '未绑定文件'}\n"
                      f"近{store.eventRetentionDays}天本经验版本的历史统计（不是当前源码通过保证）：\n"
                      f"召回={stats.get('recalled', 0)} 采用={stats.get('adopted', 0)} "
                      f"验证通过={stats.get('passed', 0)} 失败={stats.get('failed', 0)}\n{item.text}\n"
                      "证据引用: " + "; ".join(f"{proof.session}/{proof.message}/{proof.toolCallId}" for proof in item.evidence)
                      + "\n来源指纹: " + "; ".join(f"{fingerprint.path}={fingerprint.digest}" for fingerprint in item.fingerprints))
            output += "\n复验约定: " + "; ".join(item.verification)
        if not fitsMemoryBudget(output, 8192):
            return "记忆超过读取预算；请用 Read 分段查看：" + str(hits[0].entry.path)
        if ctx.memoryEvidence is not None and not args.get("historical", False):
            context = ctx.memoryEvidence()
            for view in hits[:args.get("limit", 6)]:
                await store.recordEvent(view.entry, "recalled", session=context["session"],
                                        reference=context["turn"])
        return output

    descriptions = _TEXT["parameters"]
    return Tool(
        name="MemoryRead", description=_TEXT["description"], descriptionEn=_TEXT["descriptionEn"],
        capability="read", handler=read,
        schema=objectSchema({
            "query": {"type": "string", "minLength": 1, "description": descriptions["query"]},
            "scope": {"type": "string", "enum": ["project", "user", "knowledge"]},
            "historical": {"type": "boolean", "description": "显式审计过期或被取代项；不得当成当前事实"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": descriptions["limit"]},
        }, ["query"]),
    )
