"""Keep project-granted authority bound to the particular rules reviewed by the user."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ..config.native_json import readNativeObjectForWrite
from ..config.settings_store import updateUserSettings
from ..tools.types import ToolRejected
from .settings import AutoModeRules, PermissionsConfig, parseSettings

Entry = tuple[str, str, str]
_RESTRICT = {"deny", "ask", "autoMode.deny", "bashClassifier"}


def _restricts(entry: Entry) -> bool:
    return entry[1] in _RESTRICT or entry[1:] == ("defaultMode", "plan")


def _effective(approved: set[Entry], proposed: set[Entry]) -> set[Entry]:
    pending = {row[0] for row in proposed - approved if not _restricts(row)}
    result = {row for row in approved if row in proposed or _restricts(row) or row[0] in pending}
    for row in proposed:
        if _restricts(row):
            if row[1] == "defaultMode":
                result = {old for old in result if old[:2] != row[:2]}
            result.add(row)
    return result


def entries(source: Path, config: PermissionsConfig) -> set[Entry]:
    result = {(str(source), key, item) for key in ("allow", "ask", "deny", "additionalDirectories")
              for item in config[key]}
    if "defaultMode" in config:
        result.add((str(source), "defaultMode", config["defaultMode"]))
    auto = config.get("autoMode", AutoModeRules())
    for key, values in (("allow", auto.get("allow", [])), ("deny", auto.get("deny", [])),
                        ("environment", auto.get("environment", []))):
        result.update((str(source), "autoMode." + key, item) for item in values)
    return result


def settings(source: Path, effective: set[Entry]) -> PermissionsConfig:
    result: dict[str, Any] = {}
    for path, key, value in sorted(effective):
        if path != str(source):
            continue
        if key == "defaultMode":
            result[key] = value
        elif key.startswith("autoMode."):
            result.setdefault("autoMode", {}).setdefault(key.split(".")[1], []).append(value)
        else:
            result.setdefault(key, []).append(value)
    return parseSettings(json.dumps({"permissions": result}))


class ProjectReview:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.proposed: set[Entry] = set()
        self.approved: set[Entry] = set()

    @staticmethod
    def _unpack(document: dict[str, Any]) -> set[Entry]:
        rows = document.get("rules", [])
        if not isinstance(rows, list) or any(
            not isinstance(row, list) or len(row) != 3 or not all(isinstance(v, str) for v in row)
            for row in rows
        ):
            raise ToolRejected("项目规则审批记录格式无效。")
        return {(row[0], row[1], row[2]) for row in rows}

    def update(self, proposed: set[Entry]) -> set[Entry]:
        self.proposed = proposed
        self.approved = self._unpack(readNativeObjectForWrite(self.path))
        # Tightening applies immediately. A later commit cannot silently remove that restriction.
        effective = _effective(self.approved, proposed)
        if effective != self.approved:
            def tighten(doc: dict[str, Any]) -> bool:
                current = self._unpack(doc)
                self.approved = _effective(current, proposed)
                doc["rules"] = sorted(self.approved)
                return self.approved != current

            updateUserSettings(self.path, tighten)
        return self.approved

    @property
    def fingerprint(self) -> str:
        pair = [sorted(self.approved), sorted(self.proposed)]
        return hashlib.sha256(json.dumps(pair).encode()).hexdigest()[:20]

    def describe(self) -> str:
        if self.proposed == self.approved:
            return "项目权限规则已认可。"
        lines = ["项目权限规则的待认可变更："]
        for sign, changes in (("+", self.proposed - self.approved), ("-", self.approved - self.proposed)):
            for path, key, value in sorted(changes):
                lines.append(f"{sign} {key} {json.dumps(value, ensure_ascii=False)} ({json.dumps(path, ensure_ascii=False)})")
        lines.append("/permissions approve " + self.fingerprint)
        return "\n".join(lines)

    def accept(self, fingerprint: str) -> bool:
        if fingerprint != self.fingerprint or self.proposed == self.approved:
            return False

        def approve(doc: dict[str, Any]) -> bool:
            if self._unpack(doc) != self.approved:
                return False
            doc["rules"] = sorted(self.proposed)
            return True

        return updateUserSettings(self.path, approve)

    def remember(self, source: Path, kind: str, rule: str, *, remove: bool = False) -> None:
        def update(doc: dict[str, Any]) -> bool:
            current = self._unpack(doc)
            entry = (str(source), kind, rule)
            changed = current - {entry} if remove else current | {entry}
            doc["rules"] = sorted(changed)
            return current != changed

        updateUserSettings(self.path, update)
