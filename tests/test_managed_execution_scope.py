"""通过已注册 Bash 和真实子进程验证执行位置、时限和单次授权。"""
import asyncio
import json
import os
import sys

import pytest

from ruocun.permissions.runtime import PermissionRuntime
from ruocun.session.session import Session
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.tool_batch import BatchCall
from ruocun.tools.types import ToolContext


def test_host_shell_uses_selected_workspace_and_user_execution_location(tmp_path):
    project = tmp_path / "project"
    server = project / "server"
    server.mkdir(parents=True)
    outside = tmp_path / "report"
    registry = ToolRegistry()
    registry.register(execShellTool)
    command = 'echo synthetic > "' + str(outside) + '"'
    ctx = ToolContext(str(project), cwd=str(server), sandboxEnabled=False)
    result = asyncio.run(registry.dispatch("Bash", json.dumps({"command": command}), ctx))
    assert "[exit 0," in result
    assert outside.read_text().strip() == "synthetic"


def test_foreground_timeout_terminates_tree_without_canceling_next_call(tmp_path):
    async def scenario():
        registry = ToolRegistry()
        registry.register(execShellTool)
        script = tmp_path / "wait.py"
        script.write_text("import time\nfrom pathlib import Path\ntime.sleep(1)\nPath('late').touch()\n")
        ctx = ToolContext(str(tmp_path), sandboxEnabled=False)
        command = f'"{sys.executable}" -I "{script}"'
        result = await registry.dispatch("Bash", json.dumps({"command": command, "timeout_ms": 100}), ctx)
        assert "超时" in result and "100ms" in result
        assert not ctx.signal.is_set()
        assert "[exit 0," in await registry.dispatch("Bash", json.dumps({"command": "echo alive"}), ctx)
        await asyncio.sleep(1.1)
        assert not (tmp_path / "late").exists()
    asyncio.run(scenario())


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
def test_directory_grant_scope_through_registered_bash(tmp_path):
    async def scenario():
        project, outside = tmp_path / "project", tmp_path / "outside"
        project.mkdir()
        outside.mkdir()
        server = project / "server"
        server.mkdir()
        prompts = []
        async def approve(requests):
            prompts.extend(item for item in requests if item["id"] == "sandbox-shell-write")
            return {item["id"]: "once" for item in requests}

        runtime = PermissionRuntime(project, Session("", "synthetic", env={}), [], approve, True, True, (), set())
        registry = ToolRegistry()
        registry.register(execShellTool)
        ctx = ToolContext(str(project), cwd=str(server), getShellPlan=runtime.getShellPlan,
                          authorizeSandboxShell=runtime.authorizeSandboxShell, shellTask=runtime.shellTask,
                          sandboxEnabled=True)
        async def write(path, scope=None):
            args = {"command": f'echo synthetic>"{path}"'}
            if scope:
                args.update(additionalWriteDirectories=[str(outside)], writeScope=scope)
            raw = json.dumps(args)
            assert (await runtime.authorizeBatch([BatchCall("shell", execShellTool, raw)], executionCwd=server))["shell"]
            return await registry.dispatch("Bash", raw, ctx)

        runtime.setDeckMode("default")
        runtime.acceptUserInput("task-one", "导出两份合成测试报告")
        assert "[exit 0," in await write(project / "sibling")
        assert "[exit 0," in await write(outside / "a", "once")
        assert "exit 0," not in await write(outside / "denied")
        assert "[exit 0," in await write(outside / "b", "task")
        assert "[exit 0," in await write(outside / "c", "task")
        assert len(prompts) == 2
        runtime.endTask()
        await runtime.waitForShellRevocation()
        runtime.acceptUserInput("task-two", "开始新的导出")
        assert "[exit 0," in await write(outside / "d", "task")
        assert len(prompts) == 3
        assert sorted(path.name for path in outside.iterdir()) == list("abcd")
    asyncio.run(scenario())


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
def test_task_end_stops_scoped_monitor_but_independent_monitor_writes_until_stop(tmp_path):
    from test_n15_managed_shell import _run_case

    # 在新进程中绑定并验证受控 SQLite DLL，避免与其它用例已加载的 DLL 混用。
    _run_case(
        "import runpy,sys; from pathlib import Path; sys.path.insert(0,sys.argv[3]); "
        + f"runpy.run_path({__file__!r})['_monitor_task_lifetimes'](Path(sys.argv[1]))",
        tmp_path,
    )


def _monitor_task_lifetimes(tmp_path):
    from pathlib import Path

    from ruocun.agent.background_runtime import BackgroundRuntime
    from ruocun.agent.tasks import TaskManager
    from ruocun.session.conversation import Conversation
    from ruocun.session.runtime import (
        verify_controlled_runtime,
        verify_official_archive,
    )
    from ruocun.tools.monitor import monitorTool
    from ruocun.tools.task_stop import taskStopTool

    async def wait(check):
        async with asyncio.timeout(12):
            while not check():
                await asyncio.sleep(.03)

    async def scenario():
        project, reports = tmp_path / "project", tmp_path / "reports"
        project.mkdir()
        reports.mkdir()
        script = project / "ticker.py"
        script.write_text("import sys,time\nfrom pathlib import Path\n"
                          "for i in range(400):\n with Path(sys.argv[1]).open('ab') as f: f.write(b'.')\n time.sleep(.05)\n")
        archive = Path(__file__).parent / "fixtures/sqlite-dll-win-x64-3540100.zip"
        sqlite = verify_controlled_runtime(verify_official_archive(archive.resolve(), tmp_path / "dll"))
        session = Session("", "synthetic", env={})
        store = await Conversation.open(tmp_path / "session", "scope", project, sqlite, session, "synthetic-key", resume=False)
        background = BackgroundRuntime(store=store, workspaceRoot=project)
        await background.bind()
        manager = TaskManager(store, background)
        prompts = []
        async def approve(requests):
            prompts.extend(item for item in requests if item["id"] == "sandbox-shell-write")
            return {item["id"]: "once" for item in requests}
        permits = PermissionRuntime(project, session, [], approve, True, True, (), set())
        permits.setDeckMode("default")
        permits.acceptUserInput("one", "检查两个合成持续监控")
        registry = ToolRegistry()
        for tool in (monitorTool, taskStopTool):
            registry.register(tool)
        ctx = ToolContext(str(project), taskManager=manager, sandboxEnabled=True,
                          getShellPlan=permits.getShellPlan, authorizeSandboxShell=permits.authorizeSandboxShell,
                          shellTask=permits.shellTask)
        async def start(name):
            args = {"command": f'"{sys.executable}" -I "{script}" "{reports / name}"', "description": name,
                    "additionalWriteDirectories": [str(reports)], "writeScope": name, "persistent": True}
            raw = json.dumps(args)
            assert await permits.authorize(monitorTool, raw)
            await store.intent(name, "Monitor", raw, True)
            ack = await registry.dispatch("Monitor", raw, ctx)
            await store.result(name, ack)
            return next(task for task in manager.all() if task.description == name)
        try:
            scoped = await start("task")
            independent = await start("background")
            first, second = reports / "task", reports / "background"
            await wait(lambda: first.exists() and second.exists())
            permits.endTask()
            await permits.waitForShellRevocation()
            assert scoped.status == "canceled"
            fixed, advancing = first.stat().st_size, second.stat().st_size
            await wait(lambda: second.stat().st_size > advancing)
            assert first.stat().st_size == fixed
            assert len(prompts) == 2 and "后台进程树" in prompts[-1]["summary"]
            args = json.dumps({"id": independent.id})
            await store.intent("stop", "TaskStop", args, True)
            await store.result("stop", await registry.dispatch("TaskStop", args, ctx))
            await wait(lambda: independent.status == "canceled")
            fixed = second.stat().st_size
            await asyncio.sleep(.2)
            assert second.stat().st_size == fixed
        finally:
            await manager.close()
            await store.close()
    asyncio.run(scenario())


def test_file_tools_resolve_relative_to_cwd_within_open_project(tmp_path):
    from ruocun.tools.write_file import writeFileTool

    project = tmp_path / "project"
    server, client = project / "server", project / "client"
    server.mkdir(parents=True)
    client.mkdir()
    ctx = ToolContext(str(project), cwd=str(server))
    registry = ToolRegistry()
    registry.register(writeFileTool)
    asyncio.run(registry.dispatch("Write", json.dumps({"path": "../client/report.txt", "content": "ok"}), ctx))
    assert (client / "report.txt").read_text() == "ok"


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
def test_detached_bash_loses_task_directory_at_task_end(tmp_path):
    from test_n15_managed_shell import _CODE, _run_case

    scenario = r'''
from ruocun.permissions.runtime import PermissionRuntime
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.types import ToolContext

async def scenario():
    store, session = await open_store()
    manager = ManagedShellManager(root/'session', 'one', store,
        runner_command=role+['--ruocun-shell-runner'], helper_command=role+['--ruocun-ipc-helper'])
    project, reports = root/'project', root/'external-reports'
    project.mkdir()
    reports.mkdir()
    async def approve(requests):
        return {item['id']: 'once' for item in requests}
    runtime = PermissionRuntime(project, session, [], approve, True, True, (), set())
    runtime.acceptUserInput('scoped-bash', '运行合成报告生成器')
    reg = ToolRegistry()
    reg.register(execShellTool)
    ctx = ToolContext(str(project), getShellPlan=runtime.getShellPlan, authorizeSandboxShell=runtime.authorizeSandboxShell,
                      managedShell=manager, sandboxEnabled=True, shellTask=runtime.shellTask)
    try:
        script = project/'writer.py'
        script.write_text("import sys,time\nfrom pathlib import Path\nfor i in range(400):\n with Path(sys.argv[1]).open('ab') as f:f.write(b'x')\n time.sleep(.05)\n")
        target = reports/'ticks'
        raw = json.dumps({'command': f'"{sys.executable}" -I "{script}" "{target}"', 'background':True,
                          'writeScope':'task', 'additionalWriteDirectories':[str(reports)]})
        await store.intent('run','Bash',raw,True)
        assert await runtime.authorize(execShellTool, raw)
        ack = await reg.dispatch('Bash', raw, ctx)
        await store.result('run',ack)
        async with asyncio.timeout(12):
            while not target.exists(): await asyncio.sleep(.03)
        runtime.endTask()
        await runtime.waitForShellRevocation()
        stopped = target.stat().st_size
        await asyncio.sleep(.2)
        assert target.stat().st_size == stopped
        assert (await store.recover())[0].status == 'canceled'
    finally:
        await cleanup(manager,store)

asyncio.run(scenario())
'''
    _run_case(_CODE[:_CODE.index("async def scenario():")] + scenario, tmp_path)


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
@pytest.mark.parametrize(("mode", "rule", "execute", "source"), [
    ("default", None, False, "human"), ("auto", None, True, "classifier"),
    ("auto", "ask", False, "human"), ("bypassPermissions", "ask", True, None),
    ("bypassPermissions", "deny", False, None), ("plan", None, False, None),
])
def test_extra_directory_approval_uses_mode_for_concrete_scope(tmp_path, mode, rule, execute, source):
    from ruocun.config.compat import Compatibility
    from ruocun.permissions.runtime import createPermissionRuntime
    from ruocun.permissions.settings import emptyPermissions
    from ruocun.tools.types import ToolRejected

    async def scenario():
        project, reports = tmp_path / "project", tmp_path / "reports"
        project.mkdir()
        reports.mkdir()
        target = reports / "scoped.txt"
        sources = []
        async def ask(requests):
            for request in requests:
                if request["toolName"] == "SandboxWriteDirectory":
                    sources.append("human")
            return {item["id"]: "deny" if item["toolName"] == "SandboxWriteDirectory" else "once" for item in requests}
        async def classify(tool, raw, messages):
            if tool == "SandboxWriteDirectory":
                details = json.loads(raw)
                assert os.path.normcase(details["directory"]) == os.path.normcase(str(reports))
                assert details["writeScope"] == "task" and details["description"] == "产出测试报告"
                assert details["command"] == command and details["taskId"] == "reports"
                sources.append("classifier")
            return True
        config = {**emptyPermissions(), "allow": ["Bash"]}
        if rule:
            config[rule] = ["SandboxWriteDirectory"]
        runtime = await createPermissionRuntime(project, tmp_path/"user", Compatibility(1, ()),
                                                Session("", "s", env={}), config, input, env={}, interactive=True,
                                                approvalPrompt=ask, projectTrusted=True)
        runtime.acceptUserInput("reports", "生成一份合成测试报告")
        runtime.setDeckMode(mode)
        runtime.bindClassifier(classify, lambda: [])
        ctx = ToolContext(str(project), getShellPlan=runtime.getShellPlan, shellTask=runtime.shellTask,
                          authorizeSandboxShell=runtime.authorizeSandboxShell, sandboxEnabled=True)
        reg = ToolRegistry()
        reg.register(execShellTool)
        command = f'echo synthetic>"{target}"'
        raw = json.dumps({"command": command, "description": "产出测试报告",
                          "writeScope": "task", "additionalWriteDirectories": [str(reports)]})
        if await runtime.authorize(execShellTool, raw):
            if execute:
                assert "exit 0," in await reg.dispatch("Bash", raw, ctx)
            else:
                with pytest.raises(ToolRejected):
                    await reg.dispatch("Bash", raw, ctx)
        assert target.exists() == execute
        assert sources == ([source] if source else [])
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["directory-ask", "command-deny", "unrelated"])
def test_directory_approval_rechecks_parent_rules_before_returning_the_plan(tmp_path, change):
    from ruocun.tools.sandbox import prepareSandboxPlan
    from ruocun.tools.types import ToolRejected

    async def scenario():
        project, outside = tmp_path / "workspace", tmp_path / "reports"
        project.mkdir()
        outside.mkdir()
        parent = PermissionRuntime(project, Session("", "fixture", env={}), [], input, True, False, (), set())
        parent.acceptUserInput("one", "生成报告")
        async def judge(name, raw, messages):
            if name == "SandboxWriteDirectory":
                await parent.command("/permissions add " + {"directory-ask": "ask SandboxWriteDirectory",
                    "command-deny": "deny Bash", "unrelated": "deny Read(unrelated)"}[change])
            return True
        parent.bindClassifier(judge, lambda: [])
        child = parent.forAgent(project, Session("", "fixture", env={}), "auto")
        ctx = ToolContext(str(project), sandboxEnabled=True, authorizeSandboxShell=child.authorizeSandboxShell)
        command = "echo fixture"
        assert await child.authorize(execShellTool, json.dumps({"command": command}))
        plan = child.getShellPlan(command, str(project))
        async def request():
            return await prepareSandboxPlan(plan, ctx, [str(outside)])
        if change == "unrelated":
            assert (await request()).additionalWriteDirectories
        else:
            with pytest.raises(ToolRejected):
                await request()
    asyncio.run(scenario())



def test_late_confirmed_shell_exit_releases_a_previously_failed_revocation(tmp_path):
    import threading

    async def scenario():
        runtime = PermissionRuntime(tmp_path, Session("", "fixture", env={}), [], input, False, False, (), set())
        runtime.acceptUserInput("one", "导出文件")
        lease = runtime.shellTask().acquire(threading.Event())
        async def failed_stop():
            raise RuntimeError("fixture stop unconfirmed")
        lease.transfer(failed_stop)
        runtime.endTask()
        with pytest.raises(RuntimeError, match="fixture stop unconfirmed"):
            await runtime.waitForShellRevocation()
        lease.finish()
        await runtime.waitForShellRevocation()
    asyncio.run(scenario())


def test_foreground_group_query_failure_keeps_the_directory_lease_unconfirmed(tmp_path, monkeypatch):
    from ruocun.platform.process_tree import ShellGroupExitUnconfirmed
    from ruocun.platform.shell_lifetime import ShellTaskLifetime
    from ruocun.tools import exec_shell

    async def uncertain(*_):
        raise ShellGroupExitUnconfirmed("fixture group status unknown")

    async def scenario():
        owner = ShellTaskLifetime()
        ctx = ToolContext(str(tmp_path), shellTask=lambda: owner)
        monkeypatch.setattr(exec_shell, "_execute", uncertain)
        with pytest.raises(ShellGroupExitUnconfirmed):
            await execShellTool.handler({"command": "echo ready", "additionalWriteDirectories": [str(tmp_path)]}, ctx)
        with pytest.raises(ShellGroupExitUnconfirmed):
            await asyncio.gather(*owner.revoke())
    asyncio.run(scenario())
