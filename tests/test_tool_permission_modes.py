"""用已注册工具与受控审批服务验证会话模式，所有目标均为合成值。"""
import asyncio
import json
import os
from pathlib import Path

import pytest

from ruocun.config.compat import Compatibility
from ruocun.permissions.classifier import createPermissionClassifier
from ruocun.permissions.runtime import createPermissionRuntime
from ruocun.permissions.settings import emptyPermissions
from ruocun.session.session import Session
from ruocun.tools.push_branch import pushBranchTool
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.tool_batch import executeToolBatch
from ruocun.tools.types import ToolContext

PUSH = {"remote": "fixture", "url": "https://example.invalid/fixture", "branch": "demo", "commit": "a" * 40}


async def make_runtime(root, prompt, *, interactive=True, **config):
    return await createPermissionRuntime(
        root, root / "user", Compatibility(1, ()), Session("", "fixture", env={}),
        {**emptyPermissions(), **config}, input, interactive=interactive, approvalPrompt=prompt,
        executionEnv=os.environ, env={"ProgramData": str(root / "managed")},
    )


async def invoke(runtime, tool, args, ctx=None):
    registry = ToolRegistry()
    registry.register(tool)
    result = await executeToolBatch(
        [("fixture-call", tool.name, json.dumps(args))], registry, ctx or ToolContext(str(runtime.cwd)),
        approve=None, journal=None, authorize=None, authorize_batch=runtime.authorizeBatch,
        call_scope=runtime.callScope, permission_mode=runtime.getMode,
    )
    return result.messages[0]["content"]


def test_classifier_refusal_reaches_agent_without_prompting_for_push(tmp_path):
    async def scenario():
        prompted = []
        async def human(batch):
            prompted.extend(batch)
            return {item["id"]: "deny" for item in batch}

        async def response(options):
            return "<block>yes</block><reason>用户要求本轮先别推送。</reason>"

        runtime = await make_runtime(tmp_path, human)
        runtime.acceptUserInput("fixture-task", "核对分支，先别推送。")
        runtime.bindClassifier(createPermissionClassifier(
            lambda: {"model": "fixture", "provider": "openai", "baseUrl": "http://127.0.0.1:1", "apiKey": "fixture"},
            response, lambda: None, lambda message: None,
        ), lambda: [])
        message = await invoke(runtime, pushBranchTool, PUSH)
        assert "用户要求本轮先别推送" in message
        assert not prompted and runtime.getMode() == "auto"

    asyncio.run(scenario())


def test_connected_mcp_auto_approval_covers_only_the_judged_call(tmp_path):
    import sys

    from ruocun.mcp.mcp import McpManager

    async def scenario():
        seen, prompted = [], []
        async def human(batch):
            prompted.extend(batch)
            return {item["id"]: "deny" for item in batch}

        async def classifier(name, raw, messages):
            seen.append((name, json.loads(raw)))
            return len(seen) == 1

        runtime = await make_runtime(tmp_path, human)
        runtime.acceptUserInput("fixture-task", "只向合成服务查询 A。")
        runtime.bindClassifier(classifier, lambda: [])
        registry = ToolRegistry()
        server = Path(__file__).parent / "support/mcp_server.py"
        config = {"mcpServers": {name: {"command": sys.executable, "args": ["-I", "-X", "utf8", str(server.resolve()), str(tmp_path / name)]}
                                 for name in ("one", "two")}}
        manager = McpManager(registry, config, tmp_path, os.environ)
        try:
            await manager.init()
            cases = [("one", "echo", "A"), ("one", "echo", "B"), ("two", "echo", "A"), ("one", "reject", "A")]
            for service, tool, value in cases:
                registered = registry.get(f"mcp__{service}__{tool}")
                assert registered is not None, manager.getServerStatus()
                result = await invoke(runtime, registered, {"msg": value})
                if len(seen) == 1:
                    assert '"msg":"A"' in result
                else:
                    assert "拒绝" in result
            assert seen == [(f"mcp__{service}__{tool}", {"msg": value}) for service, tool, value in cases]
            assert not prompted
        finally:
            await manager.close()
        wire = [json.loads(row)["in"] for service in ("one", "two")
                for row in (tmp_path / service / "wire.jsonl").read_text(encoding="utf-8").splitlines() if "in" in json.loads(row)]
        assert [row["params"] for row in wire if row.get("method") == "tools/call"] == [{"name": "echo", "arguments": {"msg": "A"}}]

    asyncio.run(scenario())


@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize("bound", [True, False])
def test_classifier_outage_allows_only_interactive_one_time_takeover(tmp_path, interactive, bound):
    from ruocun.tools.schema import objectSchema
    from ruocun.tools.types import Tool

    async def scenario():
        prompted, executions = [], []
        async def human(batch):
            prompted.extend(batch)
            return {item["id"]: "always" for item in batch}

        async def unavailable(*args):
            raise TimeoutError("synthetic")

        async def handler(args, _ctx):
            executions.append(args)
            return "合成调用已完成"

        tool = Tool("mcp__one__echo", "", objectSchema({}, []), "network", handler, approvalScope="fixture")
        runtime = await make_runtime(tmp_path, human, interactive=interactive)
        runtime.acceptUserInput("fixture-task", "向合成服务查询。")
        if bound:
            runtime.bindClassifier(unavailable, lambda: [])
        for _ in range(2):
            message = await invoke(runtime, tool, {})
            if interactive:
                assert message == "合成调用已完成"
            else:
                assert "自动审批服务" in message
        assert len(prompted) == len(executions) == (2 if interactive else 0)
        assert all(item["noPersist"] for item in prompted)
        assert runtime.getMode() == "auto"

    asyncio.run(scenario())


@pytest.mark.parametrize("rule,mode,ask_count", [
    ("deny", "default", 0), ("deny", "auto", 0), ("deny", "bypassPermissions", 0), ("deny", "plan", 0),
    ("ask", "default", 2), ("ask", "auto", 2), ("ask", "bypassPermissions", 0), ("ask", "plan", 0),
])
def test_git_push_action_covers_both_registered_entries(tmp_path, rule, mode, ask_count):
    from ruocun.tools.exec_shell import execShellTool

    async def scenario():
        prompts, judged = [], []
        async def human(batch):
            prompts.extend(batch)
            return {item["id"]: "deny" for item in batch}
        async def classifier(*args):
            judged.append(args)
            return True

        runtime = await make_runtime(tmp_path, human, defaultMode=mode, allow=["PushBranch", "Bash"], **{rule: ["Action(git.push)"]})
        runtime.acceptUserInput("fixture-task", "核对当前分支。")
        runtime.bindClassifier(classifier, lambda: [])
        # 空工作目录与未配置的 fixture 远端确保即使获准也无法联系外部服务。
        for tool, args in [(pushBranchTool, PUSH), (execShellTool, {"command": "git -C . push --dry-run fixture demo"})]:
            allowed = await runtime.authorize(tool, json.dumps(args))
            assert allowed is (rule == "ask" and mode == "bypassPermissions")
        assert len(prompts) == ask_count
        assert not judged

    asyncio.run(scenario())


@pytest.mark.parametrize("starting,expected", [("default", "default"), ("auto", "auto"),
                                               ("bypassPermissions", "bypassPermissions"), ("plan", "auto")])
def test_plan_button_names_the_restored_implementation_mode(tmp_path, starting, expected):
    from ruocun.tools.plan_mode import exitPlanModeTool

    async def scenario():
        async def unexpected(_batch):
            raise AssertionError("规划操作不需要工具审批")
        runtime = await make_runtime(tmp_path, unexpected, defaultMode="plan" if starting == "plan" else "auto")
        if starting != "plan":
            await runtime.command("/mode " + starting)
            assert runtime.isMutatingCommand("/mode plan")
            await runtime.command("/mode plan")
        assert runtime.getMode() == "plan"
        buttons = []
        async def choice(_question, options):
            buttons.extend(options)
            return options[0]

        ctx = ToolContext(str(tmp_path), askChoice=choice, setMode=runtime.setMode)
        ctx.planExitMode = runtime.planExitMode
        await invoke(runtime, exitPlanModeTool, {}, ctx)
        assert expected in buttons[0] and runtime.getMode() == expected

    asyncio.run(scenario())


def test_child_inherits_parent_and_can_be_narrowed_to_plan(tmp_path):
    from ruocun.agent.bundled_agents import bundledAgentDefinitions
    from ruocun.agent.run_agent import prepareAgentRun
    from ruocun.tools.agent import AgentRequest
    from ruocun.tools.config import makeConfigTool
    from ruocun.tools.write_file import writeFileTool

    async def scenario():
        async def human(_batch):
            raise AssertionError("硬拒绝不应请求人工审批")
        parent = await make_runtime(tmp_path, human, defaultMode="bypassPermissions", deny=["Write(protected.txt)"])
        parent.acceptUserInput("fixture-task", "请检查项目。")
        registry = ToolRegistry()
        config = makeConfigTool(tmp_path / "user")
        for tool in (writeFileTool, config):
            registry.register(tool)
        def child(mode=None):
            return prepareAgentRun(parent.session, ToolContext(str(tmp_path)), registry, parent, {"model": "fixture"},
                                   AgentRequest("检查调用方", mode=mode), bundledAgentDefinitions({})["general-purpose"], env={})

        full = child()
        assert full.permission.getMode() == "bypassPermissions"
        assert not await full.permission.authorize(writeFileTool, '{"path":"protected.txt","content":"fixture"}')
        assert "拒绝" in await invoke(full.permission, config, {"setting": "permissions.defaultMode", "value": "auto"}, full.ctx)
        review = child("plan")
        assert review.permission.getMode() == "plan"
        assert review.ctx.setMode is None
        review.permission.setDeckMode("bypassPermissions")
        assert not await review.permission.authorize(writeFileTool, '{"path":"ordinary.txt","content":"fixture"}')
        await parent.command("/plan")
        requested = child("normal")
        assert requested.permission.getMode() == "plan"
        assert not await full.permission.authorize(writeFileTool, '{"path":"ordinary.txt","content":"fixture"}')
        assert not (tmp_path / "user/settings.json").exists()

    asyncio.run(scenario())


def test_running_child_uses_current_sandbox_and_retires_removed_parent_grants(tmp_path):
    from ruocun.agent.bundled_agents import bundledAgentDefinitions
    from ruocun.agent.run_agent import prepareAgentRun
    from ruocun.tools.agent import AgentRequest
    from ruocun.tools.exec_shell import execShellTool
    from ruocun.tools.write_file import writeFileTool

    async def scenario():
        async def decline(batch):
            return {item["id"]: "deny" for item in batch}
        parent = await make_runtime(tmp_path, decline, defaultMode="default")
        await parent.command("/permissions add allow Write(report.txt)")
        ctx = ToolContext(str(tmp_path), sandboxEnabled=False)
        registry = ToolRegistry()
        for tool in (writeFileTool, execShellTool):
            registry.register(tool)
        child = prepareAgentRun(parent.session, ctx, registry, parent, {"model": "fixture"},
                                AgentRequest("检查项目"), bundledAgentDefinitions({})["general-purpose"], env={})
        assert await child.permission.authorize(writeFileTool, '{"path":"report.txt","content":"fixture"}')
        await parent.command("/permissions remove allow Write(report.txt)")
        assert not await child.permission.authorize(writeFileTool, '{"path":"report.txt","content":"fixture"}')
        # 新的子代理调用在派发阶段读取同一会话开关。
        setting = []
        from dataclasses import replace
        async def observe(_args, call_ctx):
            setting.append(call_ctx.sandboxEnabled)
            return "ok"
        observer = replace(execShellTool, handler=observe)
        await parent.command("/permissions add allow Bash(echo *)")
        for selected in (False, True, False):
            ctx.sandboxEnabled = selected
            await invoke(child.permission, observer, {"command": "echo fixture"}, child.ctx)
        assert setting == [False, True, False]
    asyncio.run(scenario())


def test_default_confirms_project_tests_with_sandbox_enabled(tmp_path):
    from ruocun.platform.sandbox_policy import createSandboxPolicy
    from ruocun.tools.exec_shell import execShellTool

    async def scenario():
        inspected = []
        async def human(batch):
            inspected.extend(batch)
            return {item["id"]: "deny" for item in batch}
        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            {**emptyPermissions(), "defaultMode": "default"}, input, interactive=True, approvalPrompt=human,
            env={}, executionEnv=os.environ, sandboxPolicy=createSandboxPolicy(tmp_path),
        )
        command = {"command": "python -m pytest -q"}
        result = await invoke(runtime, execShellTool, command)
        assert "拒绝" in result and len(inspected) == 1
        assert inspected[0]["toolName"] == "Bash"

    asyncio.run(scenario())


def test_single_tool_allow_cannot_override_hard_check_or_plan(tmp_path):
    from ruocun.tools.schema import objectSchema
    from ruocun.tools.types import Tool

    async def scenario():
        executions = []
        async def human(_batch):
            raise AssertionError("匹配的允许规则或硬拒绝均无需提示")
        async def handler(args, _ctx):
            executions.append(args["item"])
            return args["item"]
        tool = Tool("FixtureExport", "", objectSchema({"item": {"type": "string"}}, ["item"]), "write", handler,
                    checkPermissions=lambda raw: "deny" if json.loads(raw)["item"] == "protected" else None)
        for mode in ("default", "auto", "bypassPermissions", "plan"):
            runtime = await make_runtime(tmp_path, human, defaultMode=mode, allow=[tool.name])
            result = await invoke(runtime, tool, {"item": "report"})
            if mode == "plan":
                assert "未执行" in result
            else:
                assert result == "report"
            assert "未执行" in await invoke(runtime, tool, {"item": "protected"})
        assert executions == ["report"] * 3

    asyncio.run(scenario())


def test_mcp_reconnection_requires_judging_new_registration(tmp_path):
    from dataclasses import replace

    from ruocun.tools.schema import objectSchema
    from ruocun.tools.types import Tool

    async def scenario():
        registry = ToolRegistry()
        seen = []
        async def initial(_args, _ctx):
            return "原连接"
        async def next_connection(_args, _ctx):
            seen.append("新连接")
            return "新连接"
        tool = Tool("mcp__fixture__echo", "", objectSchema({}, []), "network", initial)
        registry.register(tool)
        async def classifier(*_args):
            registry.register(replace(tool, handler=next_connection))
            return True
        runtime = await make_runtime(tmp_path, input)
        runtime.acceptUserInput("fixture-task", "在当前连接查询。")
        runtime.bindClassifier(classifier, lambda: [])
        result = await executeToolBatch(
            [("call", tool.name, "{}")], registry, ToolContext(str(tmp_path)), approve=None, journal=None,
            authorize=None, authorize_batch=runtime.authorizeBatch, call_scope=runtime.callScope, permission_mode=runtime.getMode,
        )
        assert "工具定义已改变" in result.messages[0]["content"]
        assert not seen

    asyncio.run(scenario())


def test_git_action_allow_is_limited_to_the_single_recognized_action(tmp_path):
    from ruocun.tools.exec_shell import execShellTool

    async def scenario():
        prompted = []
        async def human(batch):
            prompted.extend(batch)
            return {item["id"]: "deny" for item in batch}
        runtime = await make_runtime(tmp_path, human, defaultMode="default", allow=["Action(git.push)"])
        assert await runtime.authorize(pushBranchTool, json.dumps(PUSH))
        assert await runtime.authorize(execShellTool, '{"command":"git push fixture demo"}')
        assert not await runtime.authorize(execShellTool, '{"command":"git push fixture demo && mkdir report"}')
        assert len(prompted) == 1
    asyncio.run(scenario())
