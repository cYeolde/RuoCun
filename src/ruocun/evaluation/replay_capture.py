"""Opt-in capture before task effects, followed by immutable raw-trace extraction."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..memory.secrets import findSecrets
from ..session.archive import digest
from .replay_baseline import MAX_BYTES, capture_baseline, git, publish, read_json, sha
from .replay_extract import extract_trace


class ReplayRecorder:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.bindings: dict[str, dict[str, Any]] = {}
        captures = list(self.root.glob("*/capture.json"))
        if len(captures) > 4096:
            raise ValueError("回放来源过多，请先归档。")
        for file in captures:
            saved = read_json(file)
            if saved.get("id") != digest({k: v for k, v in saved.items() if k != "id"}):
                raise ValueError("回放采集身份损坏。")
            if not isinstance(saved.get("input_id"), str) or not isinstance(saved.get("binding"), dict):
                raise ValueError("回放输入绑定损坏。")
            self.bindings[saved["input_id"]] = saved["binding"]

    def begin(self, input_id: str, original: Any, cwd: Path, *, concurrent_background: bool = False) -> None:
        if input_id in self.bindings:
            return  # A resumed run must never overwrite its initial state with its result.
        project = Path(git(cwd, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        if self.root.is_relative_to(project):
            raise ValueError("回放来源目录必须在任务工作区外。")
        directory = self.root / digest(input_id)[:32]
        binding: dict[str, Any] = {"prompt_sha256": digest(original),
                                   "concurrent_background": concurrent_background}
        self.bindings[input_id] = binding
        try:
            baseline = capture_baseline(cwd, directory / "initial")
            file = directory / "initial/baseline.json"
            binding.update(baseline_file=str(file), baseline_sha256=sha(file.read_bytes()), baseline_id=baseline["id"])
        except (OSError, ValueError, RuntimeError) as error:
            binding["error"] = type(error).__name__  # No source content or credentials in notices.
        saved = {"input_id": input_id, "binding": binding}
        saved["id"] = digest(saved)
        publish(directory / "capture.json", saved)

    def finish(self, input_id: str, trace: dict[str, Any]) -> Path | None:
        if input_id not in self.bindings:
            return None  # Old/recovered work has no proven pre-effect capture.
        directory = self.root / digest(input_id)[:32]
        target = directory / "trace.json"
        if target.exists():
            # A crash may happen after publishing the immutable source and before
            # publishing its derived draft. Rebuild only the missing derivative.
            if not (directory / "drafts.json").exists():
                extract_trace(target, directory / "drafts.json")
            return target
        bindings = {**self.bindings, **{record: self.bindings[identity]
            for identity, record in trace.get("input_records", {}).items()
            if identity in self.bindings and record}}
        trace = {**trace, "schema": "ruocun-replay-source-v1", "baselines": bindings}
        raw = json.dumps(trace, ensure_ascii=False, allow_nan=False)
        if len(raw.encode()) > MAX_BYTES or findSecrets(raw):
            raise ValueError("回放来源超限或含疑似凭据，未复制到案例库。")
        publish(target, trace)
        extract_trace(target, directory / "drafts.json")
        return target
