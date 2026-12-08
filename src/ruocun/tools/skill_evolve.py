"""Model-facing candidate submission; grading, suite registration and release stay external."""

from __future__ import annotations

import json
from typing import Any

from ..memory.policy import memoryViews
from ..memory.store import MemoryStore
from ..skills.evolution import EvolutionStore
from .schema import objectSchema
from .types import Tool, ToolContext, ToolRejected


def makeSkillEvolutionTool(memory: MemoryStore) -> Tool:
    async def evolve(args: dict[str, Any], ctx: ToolContext) -> str:
        store = ctx.memoryStore or memory
        evolution = EvolutionStore(store)
        if args["action"] == "status":
            return json.dumps({"active": evolution.state(args["name"]),
                               "candidates": [{"id": item["id"], "name": item["name"], "version": item["version"],
                                               "base": item["base"]} for item in evolution.records("candidate")
                                              if item["name"] == args["name"]]}, ensure_ascii=False)
        matches = [view.entry for view in await memoryViews(store)
                   if args.get("memory") == f"{view.entry.scope}/{view.entry.memory.name}"]
        if len(matches) != 1:
            raise ToolRejected("提供唯一、有效的项目技术经验 scope/name。")
        if args.get("memory_digest") != matches[0].contentDigest:
            raise ToolRejected("经验正文版本已变或未绑定分析基线；请通过 MemoryRead 重新核对。")
        if any(skill["name"] == args["name"] and not skill.get("managed") for skill in ctx.skills):
            raise ToolRejected("不能自动覆盖人工或兼容来源的同名 Skill。")
        resources = {item["path"]: item["text"] for item in args.get("resources", [])}
        required = args.get("required_tools", ["Read"])
        if not set(required) <= (ctx.availableToolNames() if ctx.availableToolNames else set()):
            raise ToolRejected("候选引用了当前未提供的工具，请先处理依赖。")
        identity = await evolution.propose(matches[0], name=args["name"], body=args.get("body"),
            description=args.get("description"), resources=resources, requiredTools=required, paths=args.get("paths"),
            expectedBase=args.get("base_version") or None, expectedGeneration=args["generation"])
        return f"已保存候选 {identity}。未发布；由独立验收入口生成可信回执后才能启用。"

    return Tool(name="SkillEvolution", description="查看受控技能版本，或从已复验项目经验提出技能修改候选；不能配置验收、评分或自行发布。",
        capability="plan", persistentEffect=True, handler=evolve, schema=objectSchema({
            "action": {"type": "string", "enum": ["status", "propose"]}, "name": {"type": "string", "minLength": 1},
            "memory": {"type": "string"}, "base_version": {"type": "string", "description": "status 返回的当前版本；首次留空"},
            "memory_digest": {"type": "string", "description": "MemoryRead 返回的经验正文摘要；不得使用重读前的旧分析"},
            "generation": {"type": "integer", "minimum": 0, "description": "status 返回的发布代次；首次为 0"},
            "description": {"type": "string"}, "body": {"type": "string", "maxLength": 4000},
            "required_tools": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
            "paths": {"type": "array", "items": {"type": "string"}, "maxItems": 16},
            "resources": {"type": "array", "maxItems": 30, "items": objectSchema({
                "path": {"type": "string"}, "text": {"type": "string"}}, ["path", "text"])},
        }, ["action", "name", "generation"]))
