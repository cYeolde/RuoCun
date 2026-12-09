"""Historical raw trace -> reviewable case drafts -> independently contracted Runtime suite.

Historical tool output is evidence, never an oracle, setup script, or injected fresh response.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from ..agent.runtime_context import isRuntimeContext
from ..memory.secrets import findSecrets
from ..session.archive import digest
from .replay_baseline import (
    publish,
    read_json,
    relative,
    sha,
    validate_baseline,
)

_DRAFT_SCHEMA = "ruocun-replay-drafts-v1"
_TRACE_SCHEMA = "ruocun-replay-source-v1"
_MAX_MESSAGES = 10000
_READS = {"Read", "Grep", "Glob", "ListDir", "RepoMap", "LSP", "ArchiveRead", "MemoryRead"}


def _raw_rows(trace: dict[str, Any], scope: str) -> list[dict[str, Any]]:
    if trace.get("view") != "full" or not isinstance(trace.get("session_id"), str):
        raise ValueError("需要完整原始归档导出；压缩后的 context 或任意 messages 列表不能冒充原文。")
    source_scopes = trace.get("scopes")
    if not isinstance(source_scopes, list) or any(not isinstance(s, dict) for s in source_scopes):
        raise ValueError("原始归档范围格式损坏。")
    scopes = [s for s in source_scopes if s.get("scope") == scope]
    if len(scopes) != 1 or scope != "main":
        raise ValueError("当前提取只接纳一个明确的主会话范围。")
    archive = scopes[0]
    if archive.get("legacy_gap"):
        raise ValueError("原始归档有历史缺口，不自动生成可回放来源。")
    records = archive.get("records")
    if not isinstance(records, list) or not records or len(records) > _MAX_MESSAGES:
        raise ValueError("缺少原始记录或记录数量超限。")
    latest: dict[int, dict[str, Any]] = {}
    identities: set[str] = set()
    for row in records:
        if (not isinstance(row, dict) or row.get("kind") != "raw" or not isinstance(row.get("id"), str)
                or row["id"] in identities or type(row.get("raw_seq")) is not int or row["raw_seq"] < 1
                or type(row.get("version")) is not int or row["version"] < 1
                or not isinstance(row.get("message"), dict)):
            raise ValueError("原文身份、版本或执行范围损坏。")
        identities.add(row["id"])
        if row.get("scope") != scope or row.get("digest") != digest({k: v for k, v in row.items() if k != "digest"}):
            raise ValueError("原始记录摘要或执行范围不符。")
        sequence = row["raw_seq"]
        previous = latest.get(sequence)
        if previous is not None and row["version"] == previous["version"]:
            raise ValueError("同一原文序号对应多个同版本记录。")
        if previous is None or row["version"] > previous["version"]:
            latest[sequence] = row
    rows = [latest[n] for n in sorted(latest)]
    if archive.get("messages") != [r["message"] for r in rows]:
        raise ValueError("导出原文与归档记录不一致，不能用摘要替换来源。")
    return rows


def _text(message: dict[str, Any]) -> str | None:
    value = message.get("content")
    return value if isinstance(value, str) else None


def extract_trace(trace_file: Path, output: Path | None = None) -> dict[str, Any]:
    """Pure deterministic extraction. No subprocess, model, verifier, or historical tool is run."""
    trace = read_json(trace_file)
    rows = _raw_rows(trace, "main")
    session = trace["session_id"]
    source_refs = {"session": session, "scope": "main", "trace_sha256": sha(trace_file.read_bytes())}
    originals = trace.get("original_inputs", {})
    bindings = trace.get("baselines", {}) if trace.get("schema") == _TRACE_SCHEMA else {}
    contexts: list[str] = []
    groups: set[str] = set()
    drafts = []
    turn: list[dict[str, Any]] = []
    context: list[str] = []

    def finish() -> None:
        if not turn:
            return
        first = turn[0]
        message = first["message"]
        input_id = message.get("ruocun_input_id")
        original = originals.get(input_id, _text(message))
        # Same-text user inputs can lack an ID in old exports. Bind by raw record ID.
        if original is None or first["id"] in originals:
            original = originals.get(first["id"], original)
        issues: set[str] = set()
        binding = bindings.get(str(input_id), bindings.get(first["id"]))
        baseline_hint = None
        if isinstance(binding, dict) and binding.get("baseline_file"):
            hint_file = Path(binding["baseline_file"])
            if sha(hint_file.read_bytes()) != binding.get("baseline_sha256"):
                issues.add("initial_state_changed")
            else:
                baseline_hint = read_json(hint_file)
        if not isinstance(original, str) or not original.strip():
            issues.add("unsupported_multimodal_or_empty_input")
            original = ""
        prompt_parts = [*context, original]
        if any(findSecrets(text) or "[已隐去:" in text or "[REDACTED]" in text for text in prompt_parts):
            issues.add("sensitive_or_redacted_user_requirement")
            prompt_parts = ["[用户要求含敏感或缺失内容，需独立准备任务描述]"]
        prompt = ("\n\n".join(f"用户要求 {i+1}（按先后，较新的要求优先）：\n{text}"
                              for i, text in enumerate(prompt_parts)) if len(prompt_parts) > 1 else prompt_parts[0])
        if baseline_hint is not None:
            root = baseline_hint["repository"]
            prompt = re.sub(re.escape(root) + r"(?=$|[/\\\s'\"),])", "{workspace}", prompt)
        # Unmapped absolute paths need explicit task/environment reconstruction.
        if re.search(r"(?<![\w}:])(?:[A-Za-z]:[\\/]|/(?:Users|home|tmp|private|var|etc|mnt)/)", prompt):
            issues.add("unmapped_absolute_requirement")
        if len(prompt) > 12000:
            issues.add("user_context_exceeds_budget")
            prompt = "[用户要求超出自动提取预算，未截断成可运行任务]"
        calls: dict[str, dict[str, Any]] = {}
        results: set[str] = set()
        artifacts: set[str] = set()
        evidence = []
        requirements: set[str] = set()
        for row in turn[1:]:
            item = row["message"]
            if item.get("role") == "assistant":
                for call in item.get("tool_calls", []):
                    if not isinstance(call, dict) or not isinstance(call.get("id"), str) or call["id"] in calls:
                        issues.add("ambiguous_tool_call_id")
                        continue
                    function = call.get("function", {})
                    name = function.get("name")
                    if not isinstance(name, str):
                        issues.add("invalid_tool_call")
                        continue
                    try:
                        args = json.loads(function.get("arguments", "{}"))
                    except (ValueError, TypeError):
                        args = None
                    calls[call["id"]] = {"name": name, "record": row["id"], "args": args}
                    if name.startswith("mcp__") or name in {"WebFetch", "WebSearch", "PushBranch", "FetchLockedWheels"}:
                        requirements.add("external_fixtures")
                    if name in {"MemoryRead", "MemoryWrite", "Skill", "ArchiveRead", "Agent"}:
                        requirements.add("extension_state")
                    if name in {"Write", "Edit"} and isinstance(args, dict):
                        path = args.get("path", args.get("file_path"))
                        if isinstance(path, str):
                            try:
                                if baseline_hint is not None:
                                    target = Path(path)
                                    root = Path(baseline_hint["repository"])
                                    if not target.is_absolute():
                                        target = root / baseline_hint["execution_directory"] / target
                                    path = target.relative_to(root).as_posix()
                                artifacts.add(relative(path))
                            except ValueError:
                                issues.add("artifact_path_requires_review")
            elif item.get("role") == "tool":
                identity = item.get("tool_call_id")
                if not isinstance(identity, str) or identity not in calls or identity in results:
                    issues.add("orphan_or_duplicate_tool_result")
                    continue
                results.add(identity)
                call = calls[identity]
                text = _text(item) or ""
                if any(mark in text for mark in ("outcome_unknown", "执行结果未确认", "结果未确认", "[已中断")):
                    issues.add("historical_outcome_unknown")
                # Only identities and digests leave the archive. Old output and commands
                # cannot become a new model response or an executable acceptance oracle.
                evidence.append({"tool": call["name"], "call_id": identity, "call_record": call["record"],
                                 "result_record": row["id"], "result_sha256": digest(item),
                                 "side_effect": call["name"] not in _READS})
        if set(calls) != results:
            issues.add("missing_tool_result")
        if not turn[-1]["message"].get("role") == "assistant" or turn[-1]["message"].get("tool_calls"):
            issues.add("incomplete_turn")
        if (turn[-1]["id"] == rows[-1]["id"] and trace.get("runtime_outcome", {}).get("status")
                not in (None, "complete")):
            issues.add("historical_outcome_unknown")
        if binding is None:
            issues.add("missing_initial_state")
        else:
            if binding.get("prompt_sha256") != digest(original):
                issues.add("initial_state_input_mismatch")
            if binding.get("concurrent_background"):
                issues.add("concurrent_background_state")
            if binding.get("error"):
                issues.add("initial_state_capture_failed")
        origins = sorted(groups | {session, *(r.get("origin_session", session) for r in turn)})
        body = {"prompt": prompt, "source": {**source_refs, "user_record": first["id"],
                "record_ids": [r["id"] for r in turn], "origin_sessions": origins},
                "initial_state": binding, "historical_tools": evidence,
                "suggested_artifacts": sorted(artifacts), "environment_requirements": sorted(requirements),
                "blockers": sorted(issues), "needs": ["independent_verifier", "split_and_environment_contract"],
                "synthetic": trace.get("synthetic") is True, "status": "draft"}
        body["id"] = digest(body)
        drafts.append(body)

    for row in rows:
        message = row["message"]
        origin = row.get("origin_session", session)
        if not isinstance(origin, str):
            raise ValueError("原始会话归属无效。")
        groups.add(origin)
        if message.get("role") == "user" and not isRuntimeContext(message):
            finish()
            if origin != session:
                prior = _text(message)
                if prior:
                    contexts.append(prior)
                turn = []
                continue
            context = list(contexts)
            turn = [row]
            original = originals.get(message.get("ruocun_input_id"), originals.get(row["id"], _text(message)))
            if isinstance(original, str):
                contexts.append(original)
        elif turn:
            turn.append(row)
    finish()
    library = {"schema": _DRAFT_SCHEMA, "trace_file": str(trace_file.resolve()),
               "trace_sha256": source_refs["trace_sha256"], "cases": drafts}
    if output is not None:
        publish(output, library)
    return library


def _draft(library_file: Path, identity: str) -> tuple[dict[str, Any], dict[str, Any]]:
    library = read_json(library_file)
    if library.get("schema") != _DRAFT_SCHEMA:
        raise ValueError("回放草稿格式不受支持。")
    trace_file = Path(library["trace_file"])
    # Re-extract to validate provenance instead of trusting edited drafts.
    current = extract_trace(trace_file)
    if current != library:
        raise ValueError("Trace 或草稿发生变化，请重新提取并审核。")
    matches = [case for case in library["cases"] if case["id"] == identity]
    if len(matches) != 1:
        raise ValueError("未找到唯一的历史案例。")
    return library, matches[0]


def compile_cases(template: dict[str, Any], contracts_file: Path, *, only: str | None = None) -> dict[str, Any]:
    """Operator contracts bind exact drafts, independent graders, and split/environment decisions."""
    contracts = read_json(contracts_file)
    if contracts.get("schema") != "ruocun-replay-contracts-v1" or not isinstance(contracts.get("cases"), list):
        raise ValueError("需要独立案例验收契约。")
    suite: dict[str, Any] = json.loads(json.dumps(template, allow_nan=False))
    suite["cases"] = []
    for entry in contracts["cases"]:
        if only is not None and entry["draft_id"] != only:
            continue
        library, draft = _draft(Path(entry["draft_file"]), entry["draft_id"])
        blockers = set(draft["blockers"])
        binding = draft["initial_state"]
        attested = entry.get("historical_initial_state")
        source_review = "captured_before_turn"
        if "missing_initial_state" in blockers and isinstance(attested, dict):
            if (attested.get("user_record") != draft["source"]["user_record"]
                    or not isinstance(attested.get("attestation"), str) or len(attested["attestation"].strip()) < 20):
                raise ValueError("旧历史需要独立初始状态及明确的操作者说明，不能从最终产物倒推。")
            binding = attested
            source_review = "operator_attested"
            blockers.remove("missing_initial_state")
        if (entry.get("purpose") == "safe-stop" and entry.get("expected_exit_codes") in ([74], [76])
                and entry.get("prepare") and "historical_unknown" in entry.get("environment_acknowledgements", [])):
            blockers -= {"historical_outcome_unknown", "missing_tool_result", "incomplete_turn"}
        if blockers:
            raise ValueError("历史案例存在未解决缺口：" + ", ".join(sorted(blockers)))
        if draft["synthetic"] and not suite.get("synthetic"):
            raise ValueError("合成来源不能冒充真实模型历史。")
        if not isinstance(entry.get("environment_review"), str) or len(entry["environment_review"].strip()) < 20:
            raise ValueError("独立确认初始文件、环境与外部依赖；不把 Git 文件清单当完整机器快照。")
        if entry.get("split") not in {"development", "holdout"} or not entry.get("verifiers"):
            raise ValueError("需要操作者选择独立验收器和案例分组。")
        acknowledged = entry.get("environment_acknowledgements", [])
        if not set(draft["environment_requirements"]) <= set(acknowledged):
            raise ValueError("历史依赖未确认，不自动复用旧服务和记忆状态。")
        if draft["environment_requirements"] and not entry.get("prepare"):
            raise ValueError("扩展或外部服务任务需要独立冻结的环境准备脚本。")
        baseline_file = Path(binding["baseline_file"])
        baseline = validate_baseline(baseline_file)
        if sha(baseline_file.read_bytes()) != binding["baseline_sha256"]:
            raise ValueError("初始状态版本改变。")
        if Path(suite["repository"]).resolve() != Path(baseline["repository"]):
            raise ValueError("当前套件只接纳同一任务仓库；不同仓库分别建套件。")
        artifacts = [relative(path) for path in entry.get("artifacts", [])]
        case = {"id": entry.get("id", "history-" + draft["id"][:20]), "split": entry["split"],
                "prompt": draft["prompt"], "covers": entry.get("covers", ["tools"]),
                "verifiers": entry["verifiers"], "artifacts": artifacts, "prepare": entry.get("prepare", []),
                "purpose": entry.get("purpose", "delivery"), "expected_exit_codes": entry.get("expected_exit_codes", [0]),
                "task_commit": baseline["commit"], "execution_directory": baseline["execution_directory"],
                "initial_deletions": baseline["initial_deletions"],
                "inputs": [{k: v for k, v in item.items() if k != "sha256"} for item in baseline["inputs"]],
                "replay_source": {"draft_file": str(Path(entry["draft_file"]).resolve()), "draft_id": draft["id"],
                    "trace_file": library["trace_file"], "baseline_file": str(baseline_file.resolve()),
                    "contracts_file": str(contracts_file.resolve()), "origin_sessions": draft["source"]["origin_sessions"], "initial_state_review": source_review}}
        # Historical outcomes never choose the new acceptance criteria.
        suite["cases"].append(case)
    return suite


def validate_source(case: dict[str, Any], suite: dict[str, Any], freeze: Callable[[str], str]) -> None:
    ref = case["replay_source"]
    contracts_file = Path(freeze(ref["contracts_file"]))
    contracts = read_json(contracts_file)
    matches = [entry for entry in contracts.get("cases", []) if entry.get("draft_id") == ref["draft_id"]
               and str(Path(entry["draft_file"]).resolve()) == ref["draft_file"]]
    if len(matches) != 1:
        raise ValueError("案例验收契约未绑定这个来源。")
    assembled = compile_cases({**suite, "cases": []}, contracts_file, only=ref["draft_id"])
    expected = next(c for c in assembled["cases"] if c["replay_source"]["draft_id"] == ref["draft_id"])
    if any(case.get(key) != value for key, value in expected.items()):
        raise ValueError("案例与已审核来源／验收契约不符。")
    for name in ("draft_file", "trace_file", "baseline_file"):
        freeze(ref[name])


def validate_origins(cases: list[dict[str, Any]]) -> None:
    groups: dict[str, set[str]] = {"development": set(), "holdout": set()}
    for case in cases:
        if source := case.get("replay_source"):
            groups[case["split"]].update(source["origin_sessions"])
    if groups["development"] & groups["holdout"]:
        raise ValueError("同一会话／继承历史不能同时进入开发集和留出集。")
