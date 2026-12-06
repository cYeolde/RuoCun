"""为子代理交付附加程序观察的版本信息，并检查报告是否包含复核线索。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .worktree import GitBoundaryError, GitCommand

REPORT_INSTRUCTION = """[子代理交付要求]
最终回复必须是 JSON 对象（不加代码围栏）：
{"conclusion":"结论", "checks":[{"entry":"实际检查的入口或命令", "result":"观察到的结果", "source":"文件行号、日志路径或工具调用编号"}], "unresolved":["未验证或未解决的事项"]}
不要编造检查记录。没运行测试就明确写入 unresolved；只读调查可填写源码检查。
程序会附加实际目录与 Git 状态。提交不代表完整文件版本，目录有未提交改动时须说明检查覆盖。
"""


def observeVersion(cwd: str, env: dict[str, str]) -> dict[str, Any]:
    result: dict[str, Any] = {"directory": str(Path(cwd).resolve()), "commit": None, "dirty": None}
    try:
        git = GitCommand(env)
        result["commit"] = git.read(Path(cwd), "rev-parse", "--verify", "HEAD")
        status = git.read(Path(cwd), "status", "--porcelain", "--untracked-files=normal")
        result["dirty"] = bool(status)
        result["changes"] = status
    except (GitBoundaryError, OSError, UnicodeError):
        result["warning"] = "无法核实 Git 版本；目录或提交信息不能证明验收通过。"
    return result


def buildAgentReport(text: str, version: dict[str, Any], run_id: str,
                     dispatch: dict[str, Any] | None = None) -> str:
    missing = []
    try:
        report = json.loads(text)
    except (ValueError, TypeError):
        report = None
    if not isinstance(report, dict):
        report = {"raw_output": text}
        missing.append("最终回复未按报告 JSON 格式提交")
    if not isinstance(report.get("conclusion"), str) or not report["conclusion"].strip():
        missing.append("缺少结论")
    checks = report.get("checks")
    valid_checks = isinstance(checks, list) and all(
        isinstance(check, dict) and all(isinstance(check.get(key), str) and check[key].strip()
                                       for key in ("entry", "result", "source"))
        for check in checks
    )
    if not valid_checks:
        missing.append("checks 需列出入口/命令、观察结果和依据")
    unresolved = report.get("unresolved")
    if not isinstance(unresolved, list) or not all(isinstance(item, str) and item.strip() for item in unresolved):
        missing.append("缺少 unresolved 列表（无遗留项时填 []）")
    if valid_checks and not checks and not unresolved:
        missing.append("没有检查证据，也未说明未验证事项")
    if version.get("commit") is None:
        missing.append("实际 Git 版本未核实")
    return json.dumps({
        "run_id": run_id, "dispatch_context": dispatch, "observed_version": version,
        "report_status": "incomplete" if missing else "complete",
        "missing": missing, "report": report,
        "acceptance": "待主代理核对证据；报告格式完整或执行结束均不等于任务验收通过。",
    }, ensure_ascii=False, indent=2)
