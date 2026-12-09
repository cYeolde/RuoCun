"""Edit 根据已读取的内容定位替换目标，检查文件版本后原子写回，并生成可展示的改动片段。"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .file_recovery import ExactEditMerge, PreparedFileWrite, runRecoverableFileWrite
from .paths import approvedPath, checkReadBaseline
from .schema import objectSchema
from .types import Tool, ToolContext, ToolRejected

_GROUPS = ["-－—–−", '\"“”', "'‘’", ",，、", ".。", ":：", ";；", "(（", ")）", " \u00a0　"]
_LOOKALIKE = {char: f"[{re.escape(group)}]" for group in _GROUPS for char in group}


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def _lookalike_match(raw: str, old: str) -> str | None:
    if not old or _utf16_length(old) > 5000:
        return None
    pattern = "".join(_LOOKALIKE.get(char, re.escape(char)) for char in old)
    match = re.search(pattern, raw)
    return match[0] if match else None


def findActualString(raw: str, old: str) -> str | None:
    if not old:
        return None
    return old if old in raw else _lookalike_match(raw, old)


def buildEditHunk(raw: str, old: str, new: str, ctx: int = 3) -> list[str]:
    index = raw.find(old)
    if index < 0:
        return []
    next_text = raw[:index] + new + raw[index + len(old):]
    before = raw.split("\n")
    after = next_text.split("\n")
    start = raw[:index].count("\n") + 1
    end_before = raw[:index + len(old)].count("\n") + 1
    end_after = next_text[:index + len(new)].count("\n") + 1
    rows: list[str] = []
    for number in range(max(1, start - ctx), start):
        rows.append(f" {number:4} {before[number - 1]}")
    for number in range(start, end_before + 1):
        rows.append(f"-{number:4} {before[number - 1]}")
    for number in range(start, end_after + 1):
        rows.append(f"+{number:4} {after[number - 1]}")
    for number in range(end_after + 1, min(len(after), end_after + ctx) + 1):
        rows.append(f" {number:4} {after[number - 1]}")
    return rows


async def _edit(args: dict[str, Any], ctx: ToolContext) -> str:
    absolute = await approvedPath(ctx, args["path"], write=True)
    result = await runRecoverableFileWrite(absolute, ctx, lambda: _prepare_edit(absolute, args, ctx))
    if ctx.onFileWritten is not None:
        ctx.onFileWritten(absolute)
    if ctx.onFileAccessed is not None:
        ctx.onFileAccessed(absolute)
    return result


def _prepare_edit(absolute: str, args: dict[str, Any], ctx: ToolContext) -> PreparedFileWrite:
    if absolute not in ctx.readFiles:
        raise ToolRejected(f"编辑前请先用 Read 读过它:{args['path']}")
    checkReadBaseline(absolute, args["path"], ctx)
    try:
        data = Path(absolute).read_bytes()
    except OSError as exc:
        raise ToolRejected(f"编辑前无法读取文件:{args['path']}。{exc}") from exc
    raw = data.decode("utf-8", errors="replace")
    requested = args["old_string"]
    # 用旧文本锚定替换位置。空字符串无法证明要改动的是文件里的哪一段。
    if not requested:
        raise ToolRejected("old_string 不能为空;请从 Read 原文复制需要替换的内容")
    old = findActualString(raw, requested)
    if old is None:
        raise ToolRejected(f"未找到 old_string:{args['path']}")
    count = raw.count(old)
    if count > 1 and not args.get("replace_all"):
        raise ToolRejected(f"old_string 在 {args['path']} 出现 {count} 次，不唯一。"
                           "只改一处时，把周围未改动的文字同时带入 old_string 和 new_string。"
                           "要替换所有匹配时请使用 replace_all。")
    replacement = args["new_string"]
    start = raw.index(old)
    next_text = raw.replace(old, replacement)
    start_line = raw[:start].count("\n") + 1
    diff = "\n```diff\n" + "\n".join(buildEditHunk(raw, old, replacement)) + "\n```"
    if ctx.lang == "en":
        result = f"Edited {args['path']} ({count} replacement(s), line {start_line}){diff}"
    else:
        result = f"已编辑 {args['path']}(替换 {count} 处,行 {start_line}){diff}"
    source = hashlib.sha256(data).hexdigest() if ctx.persistFileRecoveryEvidence is not None else None
    merge = (ExactEditMerge(raw, start, start + len(old), replacement)
             if source is not None and old == requested and replacement != old
             and not args.get("replace_all") and raw.find(old, start + 1) < 0 else None)
    return PreparedFileWrite(next_text, result, source_sha256=source, edit_merge=merge)


editFileTool = Tool(
    name="Edit",
    description=(
        "精确替换工作区文件中的文本。先用 Read 查看目标，然后把不带行号的原文本（含缩进和换行）放入 "
        "old_string。默认只允许匹配一处；有多处时补上下文，确实要全部修改才设 replace_all。new_string "
        "为空可删除匹配片段。保留文件现有风格，修改后核对实际差异。"
    ),
    descriptionEn=(
        "Change part of a workspace file by exact match. Read it first, then supply "
        "old_string with its original spacing and newlines, leaving out the displayed line "
        "numbers. A single match is required by default. Include surrounding text to "
        "disambiguate or set replace_all for an intentional bulk edit. An empty new_string "
        "removes the match. Review the resulting diff."
    ),
    schema=objectSchema({
        "path": {"type": "string", "description": "相对工作区根目录的文件路径"},
        "old_string": {"type": "string", "description": "要被替换的原文(需唯一)"},
        "new_string": {"type": "string", "description": "替换成的新文本"},
        "replace_all": {"type": "boolean", "description": "是否替换全部出现"},
    }, ["path", "old_string", "new_string"]), capability="write", handler=_edit,
)
