"""通过绑定的记忆库保存或删除条目。写入前检查凭据、确定存储范围，并为附带出处的条目记录来源指纹。"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import date, timedelta
from importlib.resources import files
from pathlib import Path
from typing import Any, cast

from ..memory.constraints import checkConstraints, constraintTitle, renderConstraints
from ..memory.identity import checkoutRoot
from ..memory.secrets import findSecrets
from ..memory.store import MemoryStore, projectIdOf, routeScope, slug
from ..memory.types import EvidenceRef, MemoryType, Scope, SourceFingerprint, newMemory
from ..memory.validate import hashMemorySource
from .schema import objectSchema
from .types import Tool, ToolContext

_TEXT: dict[str, Any] = json.loads(files("ruocun.tools").joinpath("resources/memory-write.json").read_text("utf-8"))
_LABELS = {"project": "项目级", "user": "用户级", "knowledge": "知识库"}


def makeMemoryWriteTool(store: MemoryStore) -> Tool:
    bound_store = store
    async def write(args: dict[str, Any], ctx: ToolContext) -> str:
        store = ctx.memoryStore or bound_store.forWorkspace(Path(ctx.cwd or ctx.workspaceRoot))
        text: str = args.get("text", "")
        title: str = args.get("title", "")
        if args.get("scope") == "session":
            return "本次要求保留在当前会话，不写入跨会话记忆。"
        if args.get("delete"):
            key = (title or text).strip()
            if not key:
                return "删除失败:需提供 title 或 text 来定位要删除的记忆。"
            if args.get("scope") in {"project", "user", "knowledge"} and "/" not in key:
                key = args["scope"] + "/" + key
            result = await store.delete(key, signal=ctx.signal)
            if result.removed:
                if ctx.memoryChanged:
                    ctx.memoryChanged()
                message = f"已删除记忆(共 {len(result.removed)} 条):{'、'.join(result.removed)}"
                if result.readOnly:
                    message += "\n同名只读兼容记忆已保留。"
                return message
            if result.readOnly:
                return "删除失败:匹配记忆来自只读兼容来源。"
            if result.foreign:
                return "未删除：匹配记录属于其它项目或旧归属，请在对应项目中核对。"
            return f"未找到匹配记忆:{key}"
        if not text.strip():
            return "写入失败:text 必填(删除请用 delete: true)。"
        source: str | None = args.get("source")
        secrets: dict[str, None] = {}
        for value in (text, title, source):
            if value:
                secrets.update(dict.fromkeys(findSecrets(value)))
        if secrets:
            return f"拒绝写入记忆:疑似含密钥({'、'.join(secrets)})。请勿把凭据写进记忆;如需记录,改写成不含密钥的描述。"
        if findSecrets(json.dumps({key: args.get(key) for key in ("condition", "sources")}, ensure_ascii=False)):
            return "拒绝写入记忆：附加条件或来源包含疑似凭据。"
        kind = cast(MemoryType, args.get("type", "semantic"))
        scope = cast(Scope, args.get("scope", store.defaultScope or routeScope(kind)))
        context = ctx.memoryEvidence() if ctx.memoryEvidence else {}
        quote = args.get("user_quote", "")
        users = context.get("users", [])
        explicit = bool(isinstance(quote, str) and len(quote.strip()) >= 4
                        and any(quote in user["text"] for user in users))
        cited = [{"evidence": {"id": user["id"], "message_ref": user["id"], "kind": "user", "text": user["text"],
                               "truncated": user.get("truncated", False)},
                  "quote": quote} for user in users if explicit and quote in user["text"]]
        raw_constraints = args.get("constraints", [])
        if isinstance(raw_constraints, list):
            raw_constraints = [{**item, "source_id": cited[0]["evidence"]["id"]}
                               if isinstance(item, dict) and item.get("source_id") == "current" and len(cited) == 1
                               else item for item in raw_constraints]
        try:
            constraints = checkConstraints(raw_constraints, cited)
        except ValueError as error:
            return f"约束未写入：需完整原句、对象、动作、条件与允许/禁止方向，歧义请由用户澄清。{error}"
        if constraints:
            text = renderConstraints(constraints)
            title = constraintTitle(constraints)
            source = "user_stated"
            if findSecrets(text):
                return "约束原句包含疑似凭据，未写入。"
        if args.get("remember_again") and not explicit:
            return "恢复已忘记经验需要 user_quote 引用当前用户明确重新记住的要求。"
        global_scope = bool(re.search(r"所有项目|跨项目|全局|all projects|globally", quote, re.I)
                            or re.search(r"每次|以后都|always", quote, re.I)
                            and not re.search(r"这个项目|当前项目|本项目|this repo|this project", quote, re.I))
        if scope == "user" and not (store.agentName and kind not in {"user", "feedback"}) and not (explicit and global_scope):
            return "未写入全局习惯：请引用当前用户明确表达跨项目习惯的原文 user_quote；项目纠错默认留在项目范围。"
        if source and source not in {"user_stated", "inferred"}:
            if "://" in source:
                return "source 只接受当前检出的文件；参考链接请放在 text 中。"
            try:
                root = checkoutRoot(store.cwd)
                path = Path(source.partition("#")[0])
                path = path if path.is_absolute() else Path(ctx.cwd or store.cwd) / path
                source = path.resolve().relative_to(root).as_posix()
            except ValueError:
                return "来源不在当前检出目录内，未写入。"
        source_hash = await hashMemorySource(store.cwd, source) if source else None
        item = newMemory(
            name=slug(title or text), title=title, text=text, type=kind, today=store.today(),
            importance=args.get("importance", 5), confidence=args.get("confidence"),
            source=source, sourceHash=source_hash, origin=projectIdOf(store.cwd) if scope == "knowledge" else None,
        )
        fingerprints = []
        for path in args.get("sources", []):
            digest = await hashMemorySource(store.cwd, path)
            if digest is None:
                return "附加来源不可校验，未写入。"
            fingerprints.append(SourceFingerprint(path, digest))
        valid_until = args.get("valid_until")
        try:
            if valid_until:
                date.fromisoformat(valid_until)
            elif kind == "episodic" or kind in {"user", "feedback"} and not explicit:
                valid_until = (date.fromisoformat(store.today()) + timedelta(days=7)).isoformat()
        except ValueError:
            return "有效期须为 YYYY-MM-DD，未写入。"
        evidence = tuple(EvidenceRef(context.get("session", ""), user["id"], kind="user" if explicit else "input",
                                     excerpt=quote[:240] if explicit else "")
                         for user in users if not explicit or quote in user["text"])
        applicability = ("；".join(item.condition or item.sentence for item in constraints)
                         if constraints else args.get("condition", ""))
        item = replace(item, applicability=applicability, validUntil=valid_until,
                       trust="explicit" if explicit else "candidate", evidence=evidence,
                       constraints=constraints, originTasks=tuple(user.get("task", user["id"]) for user in users),
                       fingerprints=tuple(fingerprints))
        saved = await store.upsert(scope, item, signal=ctx.signal, rememberAgain=args.get("remember_again", False))
        if ctx.memoryChanged:
            ctx.memoryChanged()
        if ctx.memoryAudit is not None:
            ctx.memoryAudit.wrote(kind, saved.action == "updated")
        prefix = "已更新" if saved.action == "updated" else "已记住"
        return f"{prefix}({_LABELS[scope]}):{text.strip()}"

    descriptions = _TEXT["parameters"]
    fields: dict[str, dict[str, Any]] = {
        "text": {"type": "string"},
        "title": {"type": "string"},
        "type": {"type": "string", "enum": ["user", "feedback", "semantic", "procedural", "episodic"]},
        "importance": {"type": "integer", "minimum": 1, "maximum": 10},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "source": {"type": "string"},
        "scope": {"type": "string", "enum": ["project", "user", "knowledge", "session"]},
        "user_quote": {"type": "string", "description": "当前用户原文；全局习惯须含明确跨项目意图"},
        "condition": {"type": "string", "description": "该经验适用的条件与入口"},
        "sources": {"type": "array", "maxItems": 16, "items": {"type": "string"}},
        "constraints": {"type": "array", "maxItems": 4, "description": "引用规范性用户原话时必填；source_id 填 current，程序绑定当前用户消息；完整句及各字段须逐字取自原文",
                        "items": objectSchema({key: {"type": "string", **({"enum": ["forbid", "require", "allow"]}
                                                     if key == "polarity" else {})}
                                               for key in ["source_id", "sentence", "target", "action", "condition", "polarity"]},
                                              ["source_id", "sentence", "target", "action", "condition", "polarity"])},
        "valid_until": {"type": "string", "description": "YYYY-MM-DD；过期需重新核对"},
        "remember_again": {"type": "boolean", "description": "用户明确重新要求记住时，解除该条目的忘记标记"},
        "delete": {"type": "boolean"},
    }
    return Tool(
        name="MemoryWrite", description=_TEXT["description"], descriptionEn=_TEXT["descriptionEn"],
        capability="plan", persistentEffect=True, handler=write,
        schema=objectSchema({name: {**field, "description": descriptions.get(name, field.get("description", name))}
                             for name, field in fields.items()}, []),
    )
