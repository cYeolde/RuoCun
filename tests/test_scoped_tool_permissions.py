"""任务授权通过实际使用的权限入口验证，所有资料均为合成值。"""
import asyncio
import ctypes
import json
import os
import sys
from pathlib import Path

import pytest

from ruocun.config.compat import Compatibility
from ruocun.permissions.runtime import createPermissionRuntime
from ruocun.permissions.settings import emptyPermissions
from ruocun.session.contract import AcceptedInput
from ruocun.session.inputs import packQueuedInput
from ruocun.session.session import Session
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.grep_files import grepFilesTool
from ruocun.tools.read_file import readFileTool
from ruocun.tools.tool_batch import BatchCall
from ruocun.tools.types import Tool, ToolContext
from ruocun.tools.web_search import webSearchTool


def test_permission_to_use_a_connection_does_not_reveal_its_credential_file(tmp_path):
    async def scenario():
        requests = []

        async def prompt(batch):
            requests.extend(batch)
            return {item["id"]: "deny" for item in batch}

        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            {**emptyPermissions(), "allow": ["Read"]}, input, interactive=True, approvalPrompt=prompt,
            executionEnv={}, env={"ProgramData": str(tmp_path / "managed")},
        )
        target = tmp_path / ".git-credentials"
        target.write_text("synthetic-only", encoding="utf-8")
        allowed = await runtime.authorizeBatch([
            BatchCall("config", readFileTool, json.dumps({"path": str(target)}), "allow")
        ])
        assert allowed == {"config": False}
        assert len(requests) == 1 and "凭据原文" in requests[0]["summary"]
        assert "synthetic-only" not in requests[0]["summary"]

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows short path aliases")
@pytest.mark.parametrize("tool", ["Read", "Edit"])
def test_recovery_respects_canonical_denial_through_windows_short_alias(tmp_path, tool):
    project, saved_session = tmp_path / "project", tmp_path / "session"
    project.mkdir()
    target = project / "workspace-recovery-fixture.txt"
    target.write_text("synthetic", encoding="utf-8")
    get_short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
    get_short_path.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong]
    get_short_path.restype = ctypes.c_ulong
    buffer = ctypes.create_unicode_buffer(32768)
    length = get_short_path(str(target), buffer, len(buffer))
    alias = Path(buffer.value).name
    if not 0 < length < len(buffer) or alias.casefold() == target.name.casefold():
        pytest.skip("The fixture volume does not generate short file aliases")
    assert (project / alias).resolve() == target.resolve()

    async def scenario():
        async def fresh(deny):
            return await createPermissionRuntime(
                project, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
                {**emptyPermissions(), "deny": deny}, input, interactive=False, yolo=True, executionEnv={},
                env={"ProgramData": str(tmp_path / "managed")},
            )

        input_id, request = "synthetic-merge", f"编辑 {target.name}"
        first = await fresh([])
        first.bindTaskRecovery(saved_session)
        first.acceptUserInput(input_id, request)
        accepted = [AcceptedInput(input_id, 1, packQueuedInput(request, human=True), (), "consumed")]

        def allowed(runtime, path):
            if tool == "Read":
                return runtime.mayReadForRecovery(path)
            args = json.dumps({"path": path, "old_string": "synthetic", "new_string": "merged"})
            return runtime.mayMergeForRecovery(input_id, path, args)

        control = await fresh([])
        control.bindTaskRecovery(saved_session, accepted)
        assert control.canResumeAcceptedTask(input_id) and allowed(control, alias)
        denied = await fresh([f"{tool}({target.name})"])
        denied.bindTaskRecovery(saved_session, accepted)
        assert denied.canResumeAcceptedTask(input_id)
        assert not allowed(denied, target.name)
        assert not allowed(denied, alias)

    asyncio.run(scenario())


def test_ordinary_project_status_and_local_tests_need_no_permission_prompt(tmp_path):
    async def scenario():
        prompts = []

        async def prompt(batch):
            prompts.extend(batch)
            return {item["id"]: "deny" for item in batch}

        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), input, interactive=True, approvalPrompt=prompt, executionEnv=os.environ, env={},
        )
        for command in ("git status --short", "python -m pytest -q"):
            assert await runtime.authorize(execShellTool, json.dumps({"command": command}))
        assert not prompts

    asyncio.run(scenario())


def test_project_search_returns_ordinary_matches_and_skips_credential_contents(tmp_path):
    (tmp_path / ".git-credentials").write_text("fixture-marker private-fixture", encoding="utf-8")
    (tmp_path / "sample.txt").write_text("fixture-marker public-fixture", encoding="utf-8")
    result = asyncio.run(grepFilesTool.handler({"pattern": "fixture-marker"}, ToolContext(str(tmp_path))))
    assert "public-fixture" in result and "private-fixture" not in result


def test_opaque_connector_approval_cannot_authorize_another_recipient(tmp_path):
    async def scenario():
        prompts = []

        async def prompt(batch):
            prompts.extend(batch)
            return {item["id"]: "session" if len(prompts) == 1 else "deny" for item in batch}

        send = Tool("mcp__fixture__send", "发送测试报告", {}, "network", readFileTool.handler)
        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            {**emptyPermissions(), "allow": [send.name]}, input, interactive=True, approvalPrompt=prompt,
            executionEnv={}, env={"ProgramData": str(tmp_path / "managed")},
        )
        for recipient, expected in (("synthetic-a", True), ("synthetic-b", False)):
            raw = json.dumps({"recipient": recipient, "report": "sample"})
            assert await runtime.authorize(send, raw) is expected
        assert all(item["noPersist"] for item in prompts)
        assert "synthetic-b" in prompts[-1]["summary"]

    asyncio.run(scenario())


def test_public_search_does_not_authorize_sending_project_output(tmp_path):
    async def scenario():
        asked = []

        async def prompt(batch):
            asked.extend(batch)
            return {item["id"]: "deny" for item in batch}

        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), input, interactive=True, approvalPrompt=prompt, executionEnv={}, env={},
        )
        runtime.acceptUserInput("search-fixture", "请搜索 Python pathlib 文档")
        assert await runtime.authorize(webSearchTool, json.dumps({"query": "Python pathlib"}))
        assert not await runtime.authorize(webSearchTool, json.dumps({"query": "内部项目的合成构建日志\nrow=fixture"}))
        assert len(asked) == 1

    asyncio.run(scenario())


def test_remembering_a_shell_command_cannot_add_a_second_target(tmp_path):
    async def scenario():
        asked = []
        async def prompt(batch):
            asked.extend(batch)
            return {item["id"]: "session" if len(asked) == 1 else "deny" for item in batch}
        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), input, interactive=True, approvalPrompt=prompt, env={}, executionEnv=os.environ,
        )
        assert await runtime.authorize(execShellTool, json.dumps({"command": "mkdir first"}))
        assert await runtime.authorize(execShellTool, json.dumps({"command": "mkdir first"}))
        assert not await runtime.authorize(execShellTool, json.dumps({"command": "mkdir first second"}))
        assert len(asked) == 2

    asyncio.run(scenario())
