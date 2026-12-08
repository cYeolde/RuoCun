"""Empirical lifecycle is independent of source trust and derived from real receipts."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from .types import Memory

SUPPORT_TASKS = 2


def taskFingerprint(text: str) -> str:
    normalized = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text)).strip()
    return "task:" + hashlib.sha256(normalized.encode()).hexdigest()


def learningState(memory: Memory, events: Iterable[Mapping[str, Any]], digest: str = "") -> str:
    if memory.trust == "explicit" and (memory.source == "user_stated" or memory.type in {"user", "feedback"}):
        return "declared"
    records = [event for event in events if event.get("revision") == memory.revision
               and event.get("contentDigest") == digest]
    if any(event.get("evidence", {}).get("counterexample") for event in records):
        # Quarantine requires review; a failed assertion does not prove the advice false.
        return "quarantined"
    adopted = {(event.get("session"), event.get("evidence", {}).get("task"))
               for event in records if event.get("event") == "adopted"}
    checks: dict[str, set[str]] = {}
    for event in records:
        proof = event.get("evidence", {})
        if (event.get("event") == "passed" and proof.get("learning_support")
                and proof.get("task") not in memory.originTasks
                and (event.get("session"), proof.get("task")) in adopted):
            checks.setdefault(proof["task"], set()).add(proof["command"])
    tasks = [task for task, commands in checks.items()
             if memory.verification and set(memory.verification) <= commands]
    return "validated" if len(tasks) >= SUPPORT_TASKS else "pending"
