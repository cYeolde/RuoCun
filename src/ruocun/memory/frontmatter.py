"""解析和生成记忆 Markdown 的文件头元数据，兼容 Windows 的 CRLF 换行。"""

from __future__ import annotations

import json
import math
import re
from dataclasses import asdict
from typing import Any, cast

from .types import (
    EvidenceRef,
    Memory,
    MemoryConstraint,
    MemoryStatus,
    MemoryType,
    SourceFingerprint,
)

_FRAME = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)


def _number(value: str | None) -> int | float | None:
    if value is None:
        return None
    if not value:
        return 0
    try:
        if value.lower().startswith(("0x", "0o", "0b")):
            return int(value, 0)
        number = float(value)
    except ValueError:
        return None
    if math.isnan(number):
        return None
    return int(number) if number.is_integer() else number


def parseMemoryFile(name: str, raw: str) -> Memory | None:
    match = _FRAME.fullmatch(raw.replace("\r\n", "\n"))
    if match is None:
        return None
    values: dict[str, str] = {}
    for line in match[1].split("\n"):
        key, separator, value = line.partition(":")
        if separator:
            values[key.strip()] = value.strip()
    if not values.get("type") or not values.get("status"):
        return None
    importance = _number(values.get("importance"))
    try:
        metadata = json.loads(values.get("metadata", "{}"))
        if not isinstance(metadata, dict):
            return None
        evidence = tuple(EvidenceRef(**item) for item in metadata.get("evidence", []))
        fingerprints = tuple(SourceFingerprint(**item) for item in metadata.get("fingerprints", []))
        parents = tuple(metadata.get("parents", []))
        constraints = tuple(MemoryConstraint(**item) for item in metadata.get("constraints", []))
        verification = tuple(metadata.get("verification", []))
        origin_tasks = tuple(metadata.get("originTasks", []))
        if (len(evidence) > 32 or len(fingerprints) > 32 or len(parents) > 64
                or not all(isinstance(item, str) for item in parents)
                or not isinstance(metadata.get("applicability", ""), str)
                or len(constraints) > 4 or len(verification) > 4 or len(origin_tasks) > 16
                or not all(isinstance(value, str) for value in (*verification, *origin_tasks))
                or not all(isinstance(value, str) for constraint in constraints for value in asdict(constraint).values())
                or any(constraint.polarity not in {"allow", "require", "forbid"} for constraint in constraints)
                or not all(isinstance(value, str) for proof in evidence for value in asdict(proof).values())
                or not all(isinstance(value, str) for fingerprint in fingerprints
                           for value in asdict(fingerprint).values())):
            return None
        revision = int(values.get("revision", "1"))
        schema_version = int(values.get("memorySchema", "1"))
        trust = values.get("trust", "candidate")
        if trust not in {"candidate", "explicit", "evidenced"} or revision < 1 or schema_version not in {1, 2}:
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    return Memory(
        name=values.get("name") or name, title=values.get("title") or None,
        text=match[2].strip(), type=cast(MemoryType, values["type"]),
        created=values.get("created", ""), lastUsed=values.get("lastUsed", ""),
        importance=5 if importance is None else importance,
        confidence=_number(values.get("confidence")), uses=_number(values.get("uses")) or 0,
        source=values.get("source") or None, sourceHash=values.get("sourceHash") or None,
        status=cast(MemoryStatus, values["status"]), supersededBy=values.get("supersededBy") or None,
        validUntil=values.get("validUntil") or None, locked=values.get("locked") == "true",
        origin=values.get("origin") or None,
        applicability=metadata.get("applicability", ""), trust=cast(Any, trust),
        evidence=evidence, fingerprints=fingerprints, parents=parents, revision=revision,
        schemaVersion=schema_version,
        constraints=constraints, verification=verification, originTasks=origin_tasks,
    )


def _formatNumber(number: int | float) -> str:
    if math.isinf(number):
        return "-Infinity" if number < 0 else "Infinity"
    return str(number)


def serializeMemory(memory: Memory) -> str:
    lines = [f"name: {memory.name}"]
    if memory.title:
        lines.append(f"title: {memory.title}")
    lines.extend((f"type: {memory.type}", f"importance: {_formatNumber(memory.importance)}",
                  f"uses: {_formatNumber(memory.uses)}"))
    if memory.confidence is not None:
        lines.append(f"confidence: {_formatNumber(memory.confidence)}")
    lines.extend((f"created: {memory.created}", f"lastUsed: {memory.lastUsed}"))
    for key, value in (("source", memory.source), ("sourceHash", memory.sourceHash)):
        if value:
            lines.append(f"{key}: {value}")
    lines.append(f"status: {memory.status}")
    for key, value in (("supersededBy", memory.supersededBy), ("validUntil", memory.validUntil),
                       ("origin", memory.origin)):
        if value:
            lines.append(f"{key}: {value}")
    lines.append("locked: true" if memory.locked else "locked: false")
    lines.extend((f"memorySchema: {memory.schemaVersion}", f"trust: {memory.trust}", f"revision: {memory.revision}",
                  "metadata: " + json.dumps({"applicability": memory.applicability,
                      "evidence": [asdict(item) for item in memory.evidence],
                      "fingerprints": [asdict(item) for item in memory.fingerprints],
                      "constraints": [asdict(item) for item in memory.constraints],
                      "verification": memory.verification, "originTasks": memory.originTasks,
                      "parents": memory.parents}, ensure_ascii=False, separators=(",", ":"))))
    return "---\n" + "\n".join(lines) + "\n---\n" + memory.text.strip() + "\n"
