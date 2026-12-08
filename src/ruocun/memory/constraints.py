"""Conservative constraint extraction: whole user sentences, literal fields, fixed polarity.

This is a supported grammar, not unrestricted natural-language entailment and
not a permission configuration generator. Ambiguous statements fail closed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .types import MemoryConstraint

_FORBID = re.compile(r"不能|禁止|不得|不要|严禁|不可|不允许|不准|不许|不应当|\b(?:must\s+not|do\s+not|never|prohibited)\b", re.I)
_REQUIRE = re.compile(r"必须|务必|应当|\b(?:must|always|required)\b", re.I)
_ALLOW = re.compile(r"允许|可以|\b(?:may|allowed)\b", re.I)
_AMBIGUOUS = re.compile(r"不能不|不得不|不是不能|并非禁止|未禁止|不禁止|没有禁止|并非不能|不是必须|不要忘记|除非|否则|除了|可以不|"
                        r"\b(?:unless|except|not\s+only|not\s+required|not\s+forbidden|don't\s+forget)\b", re.I)


def sentences(text: str, *, truncated: bool = False) -> list[str]:
    parts = [part.strip() for part in re.split(r"(?<=[。！？!?；;])|(?<=\.)\s+|[\r\n]+", text) if part.strip()]
    if truncated and parts and parts[-1][-1] not in "。！？!?；;.":
        parts.pop()
    return parts


def polarity(sentence: str) -> str | None:
    if _AMBIGUOUS.search(sentence):
        return "ambiguous"
    if _FORBID.search(sentence):
        if _REQUIRE.search(_FORBID.sub("", sentence)) or _ALLOW.search(_FORBID.sub("", sentence)):
            return "ambiguous"
        return "forbid"
    if _REQUIRE.search(sentence):
        return "require"
    if _ALLOW.search(sentence):
        return "allow"
    return None


def checkConstraints(raw: Any, cited: Sequence[Mapping[str, Any]]) -> tuple[MemoryConstraint, ...]:
    users = {item["evidence"]["id"]: item["evidence"] for item in cited
             if item["evidence"]["kind"] == "user"}
    required: set[tuple[str, str]] = set()
    for item in cited:
        observed, quote = item["evidence"], item["quote"]
        if observed["kind"] != "user":
            continue
        parents = [sentence for sentence in sentences(observed["text"], truncated=observed.get("truncated", False))
                   if quote in sentence or sentence in quote]
        if not parents:
            raise ValueError("User citation must belong to an intact sentence")
        for sentence in parents:
            if polarity(sentence) is not None:
                required.add((observed["id"], sentence))
    if not isinstance(raw, list) or len(raw) > 4:
        raise ValueError("At most four structured constraints")
    result = []
    covered = set()
    fields = {"source_id", "sentence", "target", "action", "condition", "polarity"}
    for item in raw:
        if not isinstance(item, dict) or set(item) != fields or not all(isinstance(v, str) for v in item.values()):
            raise ValueError("Invalid constraint fields")
        observed = users.get(item["source_id"])
        sentence = item["sentence"]
        if (observed is None or sentence not in sentences(observed["text"], truncated=observed.get("truncated", False))
                or len(sentence) > 1000 or not item["target"] or not item["action"]
                or item["target"] not in sentence or item["action"] not in sentence
                or polarity(item["action"]) is not None or polarity(item["target"]) is not None
                or item["condition"] and item["condition"] not in sentence):
            raise ValueError("Constraint must retain whole user sentence and literal fields")
        actual = polarity(sentence)
        if actual not in {"forbid", "require", "allow"} or item["polarity"] != actual:
            raise ValueError("Unsupported or reversed constraint polarity")
        covered.add((item["source_id"], sentence))
        result.append(MemoryConstraint(item["target"], item["action"], item["polarity"], item["condition"],
                                       sentence, observed.get("message_ref", observed["id"])))
    if not required <= covered:
        raise ValueError("Normative user citation requires its complete structured constraint")
    return tuple(result)


def renderConstraints(items: Sequence[MemoryConstraint]) -> str:
    labels = {"forbid": "禁止", "require": "要求", "allow": "用户声明允许（仍受当前权限限制）"}
    return "\n".join(f"[{labels[item.polarity]}] 对象={item.target}；动作={item.action}；"
                     f"条件={item.condition or '未另附条件'}；完整原句={item.sentence}" for item in items)


def constraintTitle(items: Sequence[MemoryConstraint]) -> str:
    labels = {"forbid": "禁止", "require": "要求", "allow": "允许"}
    return ("项目约束：" + "；".join(f"{labels[item.polarity]}{item.action}/{item.target}" for item in items))[:96]
