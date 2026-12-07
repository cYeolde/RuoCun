import asyncio
import json
import stat
import sys
import threading
from dataclasses import replace

import pytest

from ruocun.platform.process_tree import (
    ShellLaunchRejected,
    ShellOutputDenied,
    run_foreground_plan,
)
from ruocun.platform.sandbox import sandboxExecutionPlan
from ruocun.platform.shell_plan import buildShellPlan
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.types import ToolContext, ToolRejected

pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="需要原生 POSIX 沙箱")


def _export(workspace, target, command, **kwargs):
    info = target.parent.stat()
    return replace(buildShellPlan(command, str(workspace), environ={"PATH": "/usr/bin:/bin", "HOME": str(workspace)}),
                   workspaceRoot=str(workspace), stdoutFile=str(target),
                   stdoutParentIdentity=(info.st_dev, info.st_ino), **kwargs)


def test_sandbox_generator_stdout_and_stderr(tmp_path):
    project = tmp_path.resolve()
    (project / "generator.sh").write_text("printf '%s' synthetic | tr a-z A-Z\nprintf 'diagnostic' >&2\n")
    report = project / "output with spaces"
    plan = _export(project, report, "/bin/sh generator.sh")
    observed = []
    result = run_foreground_plan(sandboxExecutionPlan(plan), threading.Event(),
                                 onRawOutput=lambda index, chunk: observed.append((index, chunk)))
    assert (result.code, result.stdout, result.stderr) == (0, "", "diagnostic")
    assert observed == [(1, b"diagnostic")]
    assert report.read_bytes() == b"SYNTHETIC"
    assert stat.S_IMODE(report.stat().st_mode) & 0o077 == 0


def test_native_policy_stops_before_workload_and_next_command_is_isolated(tmp_path):
    root = tmp_path.resolve()
    project, outside = root / "project", root / "reports"
    project.mkdir()
    outside.mkdir()
    target = outside / "result"
    plan = _export(project, target, "printf started > starts; printf result")
    for _ in range(2):
        with pytest.raises(ShellLaunchRejected, match="写入范围外") as denied:
            run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
        assert not isinstance(denied.value, ShellOutputDenied)
        assert not (project / "starts").exists() and not target.exists()


def test_ordinary_failure_and_denial_text_do_not_replay(tmp_path):
    project = tmp_path.resolve()
    report = project / "new"
    command = "printf run >> starts; printf 'permission denied' >&2; printf partial; exit 1"
    result = run_foreground_plan(sandboxExecutionPlan(_export(project, report, command)), threading.Event())
    assert (result.code, result.stderr, report.read_text()) == (1, "permission denied", "partial")
    assert (project / "starts").read_text() == "run"


def test_explicit_unsandboxed_output_rejects_replacement_and_existing_names(tmp_path):
    root = tmp_path.resolve()
    project, outside = root / "project", root / "reports"
    project.mkdir()
    outside.mkdir()
    target = outside / "new"
    plan = _export(project, target, "printf ran >> starts; printf value")
    outside.rename(root / "old-reports")
    outside.mkdir()
    with pytest.raises(ShellLaunchRejected):
        run_foreground_plan(plan, threading.Event())
    assert not (project / "starts").exists() and not target.exists()
    plan = _export(project, target, plan.command)
    result = run_foreground_plan(plan, threading.Event())
    assert (result.code, result.stdout, target.read_bytes()) == (0, "", b"value")
    for destination in (target, outside / "symlink"):
        if destination != target:
            destination.symlink_to(target)
        with pytest.raises(ShellLaunchRejected):
            run_foreground_plan(replace(plan, stdoutFile=str(destination)), threading.Event())
    assert (project / "starts").read_text() == "ran" and target.read_text() == "value"


def test_protected_destination_has_no_policy_receipt(tmp_path):
    root = tmp_path.resolve()
    project = root / "project"
    project.mkdir()
    path = root / "settings" / "active"
    path.parent.mkdir()
    plan = _export(project, path, "printf ran > starts", protectedSettings=(str(path),))
    with pytest.raises(ShellLaunchRejected) as denied:
        run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
    assert not isinstance(denied.value, ShellOutputDenied)
    assert not path.exists() and not (project / "starts").exists()


def test_registered_bash_exports_with_session_sandbox_still_enabled(tmp_path):
    root = tmp_path.resolve()
    project = root / "project"
    project.mkdir()
    context = ToolContext(str(project), sandboxEnabled=True)
    registry = ToolRegistry()
    registry.register(execShellTool)

    def export(path):
        raw = json.dumps({"command": "printf run >> starts; printf payload", "stdoutFile": str(path)})
        return asyncio.run(registry.dispatch("Bash", raw, context))

    with pytest.raises(ToolRejected):
        export(root / "blocked")
    assert not (project / "starts").exists() and not (root / "blocked").exists()
    assert "exit 0" in export(project / "allowed")
    assert (project / "allowed").read_bytes() == b"payload"
    assert (project / "starts").read_text() == "run" and context.sandboxEnabled
