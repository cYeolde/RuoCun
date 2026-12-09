"""注册 Bash 工具经过真实原生拒绝，再单独审批同一任务中的一次宿主调用。"""
import asyncio
import json
import os
import re
import sys

import pytest

from ruocun.permissions.runtime import PermissionRuntime
from ruocun.session.session import Session
from ruocun.tools.exec_shell import execShellTool
from ruocun.tools.registry import ToolRegistry
from ruocun.tools.tool_batch import BatchCall, executeToolBatch
from ruocun.tools.types import ToolContext


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
def test_report_generator_can_request_one_host_execution(tmp_path):
    async def scenario():
        project, outside = tmp_path / "project", tmp_path / "reports"
        project.mkdir()
        outside.mkdir()
        report = outside / "result.txt"
        script = project / "report.py"
        script.write_text("from pathlib import Path\nwith Path('starts').open('a') as f: f.write('1')\nprint('report')\n")
        prompts = []
        async def approve(requests):
            prompts.extend(requests)
            return {req["id"]: "once" for req in requests}

        runtime = PermissionRuntime(project, Session("", "synthetic", env={}), [], approve, True, False, (), set())
        runtime.setDeckMode("default")
        runtime.acceptUserInput("task-one", f"运行报告生成器，允许申请在宿主写入 `{report}`。")
        ctx = ToolContext(str(project), getShellPlan=runtime.getShellPlan, shellTask=runtime.shellTask,
                          sandboxEnabled=True)
        ctx.hostRetry = runtime.hostRetry
        registry = ToolRegistry()
        registry.register(execShellTool)

        async def call(**args):
            raw = json.dumps(args)
            outcome = await executeToolBatch([("report", "Bash", raw)], registry, ctx, approve=None,
                journal=None, authorize=None, authorize_batch=runtime.authorizeBatch,
                call_scope=runtime.callScope, permission_mode=runtime.getMode)
            return outcome.messages[0]["content"]

        args = {"command": f'"{sys.executable}" -I "{script}"', "stdoutFile": str(report)}
        blocked = await call(**args)
        token = re.search(r'hostRetry=([0-9a-f]{32})', blocked)
        assert token, blocked
        assert not (project / "starts").exists() and not report.exists()
        result = await call(**args, hostRetry=token[1])
        assert "[exit 0," in result, result
        assert report.read_text().strip() == "report" and (project / "starts").read_text() == "1"
        assert any("宿主" in req["summary"] and str(report) in req["summary"] and req["noPersist"] for req in prompts)
        report.rename(outside / "delivered.txt")
        assert "exit 0" not in await call(**args, hostRetry=token[1])
        assert not report.exists() and (project / "starts").read_text() == "1"
        following = await call(command=f'echo ordinary>"{outside / "next"}"')
        assert "exit 0" not in following and not (outside / "next").exists()

    asyncio.run(scenario())


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
@pytest.mark.parametrize("case", ["auto-allow", "auto-deny", "auto-fault", "auto-unrelated", "auto-new-ask", "full", "plan", "new-task",
                                  "changed-cwd", "changed-args", "explicit-deny", "explicit-ask", "declined-directory"])
def test_retry_is_bound_to_current_mode_task_and_original_call(tmp_path, case):
    from ruocun.permissions.gate import ClassifierDenial

    async def scenario():
        project, outside = tmp_path / "project", tmp_path / "reports"
        project.mkdir()
        outside.mkdir()
        child = project / "sub"
        child.mkdir()
        target = outside / "report.txt"
        reviews, humans = [], []
        async def classify(name, raw, messages):
            action = json.loads(raw)
            if action.get("executionLocation") == "host":
                reviews.append(action)
                if case == "auto-unrelated":
                    await runtime.command("/permissions add ask Read(other.txt)")
                elif case == "auto-new-ask":
                    await runtime.command("/permissions add ask Bash")
                if case == "auto-deny":
                    return ClassifierDenial("此任务要求留在沙箱内")
                if case == "auto-fault":
                    raise TimeoutError()
            return True

        async def prompt(batch):
            humans.extend(batch)
            return {item["id"]: "deny" if item["id"] == "sandbox-shell-write" else "once" for item in batch}

        runtime = PermissionRuntime(project, Session("", "synthetic", env={}), [], prompt,
                                    case != "auto-fault", False, (), set())
        runtime.setDeckMode("auto")
        runtime.bindClassifier(classify, lambda: [])
        runtime.acceptUserInput("one", f"生成合成报告 `{target}`，允许申请宿主重试。")
        ctx = ToolContext(str(project), getShellPlan=runtime.getShellPlan, shellTask=runtime.shellTask,
                          hostRetry=runtime.hostRetry, authorizeSandboxShell=runtime.authorizeSandboxShell, sandboxEnabled=True)
        registry = ToolRegistry()
        registry.register(execShellTool)
        args = {"command": "echo mode-report", "stdoutFile": str(target)}
        raw = json.dumps(args)
        assert await runtime.authorize(execShellTool, raw)
        denied = await registry.dispatch("Bash", raw, ctx)
        token = re.search(r"hostRetry=([0-9a-f]{32})", denied)
        assert token and not target.exists(), denied
        if case == "plan":
            runtime.setDeckMode("plan")
        if case in {"full", "explicit-deny"}:
            runtime.setDeckMode("bypassPermissions")
        if case in {"explicit-deny", "explicit-ask"}:
            kind = "deny" if case == "explicit-deny" else "ask"
            assert "已添加" in await runtime.command(f"/permissions add {kind} Bash")
        if case == "declined-directory":
            from ruocun.tools.types import ToolRejected
            await runtime.command("/permissions add ask SandboxWriteDirectory")
            request = json.dumps({"command": "echo request-root", "additionalWriteDirectories": [str(outside)]})
            assert await runtime.authorize(execShellTool, request)
            with pytest.raises(ToolRejected):
                await registry.dispatch("Bash", request, ctx)
        if case == "new-task":
            runtime.acceptUserInput("two", "另一个任务")
        if case == "changed-args":
            args["timeout_ms"] = 500
        raw = json.dumps({**args, "hostRetry": token[1]})
        verdict = await runtime.authorizeBatch([BatchCall("again", execShellTool, raw)],
                                              executionCwd=child if case == "changed-cwd" else project)
        assert verdict["again"] is (case in {"auto-allow", "auto-unrelated", "full", "explicit-ask"}), (case, verdict)
        if verdict["again"]:
            if case == "auto-unrelated":
                await runtime.command("/permissions add deny Write(other.txt)")
            assert "宿主执行" in await registry.dispatch("Bash", raw, ctx)
            assert target.read_text().strip() == "mode-report"
        else:
            assert not target.exists()
        if case.startswith("auto-"):
            assert len(reviews) == 1 and reviews[0]["taskId"] == "one" and reviews[0]["stdoutFile"] == str(target)
            assert reviews[0]["cwd"] == str(project) and "hostRetry" not in reviews[0]
        else:
            assert not reviews
        assert bool(humans) is (case in {"explicit-ask", "declined-directory"})
        if case == "auto-deny":
            assert "留在沙箱" in verdict.reasons["again"]

    asyncio.run(scenario())


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
def test_foreground_runner_preserves_the_refusal_and_journals_the_new_call(tmp_path):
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
    project, outside = root/'project', root/'reports'
    project.mkdir()
    outside.mkdir()
    report = outside/'out'
    async def prompt(batch):
        return {item['id']: 'once' for item in batch}
    runtime = PermissionRuntime(project, session, [], prompt, True, False, (), set())
    runtime.setDeckMode('default')
    runtime.acceptUserInput('fixture', f'生成合成报告 `{report}`，允许申请在宿主执行。')
    ctx = ToolContext(str(project), getShellPlan=runtime.getShellPlan, hostRetry=runtime.hostRetry,
                      shellTask=runtime.shellTask, managedShell=manager, sandboxEnabled=True)
    registry = ToolRegistry()
    registry.register(execShellTool)
    async def call(call_id, args):
        raw = json.dumps(args)
        assert await runtime.authorize(execShellTool, raw)
        await store.intent(call_id, 'Bash', raw, True)
        result = await registry.dispatch('Bash', raw, ctx)
        await store.result(call_id, result)
        return result
    try:
        args = {'command':'echo managed-report', 'stdoutFile':str(report)}
        result = await call('sandbox-call', args)
        token = re.search(r'hostRetry=([0-9a-f]{32})', result)
        assert token and not report.exists(), result
        assert '宿主执行' in await call('separate-host-call', {**args, 'hostRetry':token[1]})
        assert report.read_text().strip() == 'managed-report'
        following = await call('next-sandbox', {'command':f'echo following>"{outside / "following"}"'})
        assert 'exit 0' not in following and not (outside/'following').exists()
        timeout = await call('short-deadline', {'command':'echo started>short-deadline-ran', 'timeout_ms':1})
        assert '超时 1ms' in timeout and not (project/'short-deadline-ran').exists(), timeout
        records = await store.recover()
        assert len(records) == 4
        expired = next(record for record in records if record.status == 'canceled')
        receipt = json.loads((Path(expired.snapshot['run_dir'])/'terminal.json').read_text('utf-8'))
        assert receipt['payload']['started'] is False and receipt['payload']['timed_out'] is True
    finally:
        await cleanup(manager, store)
asyncio.run(scenario())
'''
    _run_case(_CODE[:_CODE.index("async def scenario():")] + scenario, tmp_path)


@pytest.mark.native_mxc
@pytest.mark.skipif(sys.platform != "win32" or not os.getenv("RUOCUN_MXC_EXEC"), reason="需要真实 Windows MXC")
@pytest.mark.parametrize("missing_backend", [False, True])
def test_missing_backend_and_program_errors_never_issue_a_host_request(tmp_path, missing_backend):
    from ruocun.tools.types import ToolRejected

    async def scenario():
        project = tmp_path / "project"
        project.mkdir()
        outside = tmp_path / "report"
        script = project / "worker.py"
        script.write_text("import sys\nfrom pathlib import Path\nPath('entered').touch()\n"
                          "sys.stderr.write('sandbox denied output, exit 1')\nraise SystemExit(7)\n")
        env = dict(os.environ)
        if missing_backend:
            env["RUOCUN_MXC_EXEC"] = str(tmp_path / "unavailable" / "wxc-exec.exe")
        async def no_prompt(_batch):
            raise AssertionError("全权放行不应弹窗")
        runtime = PermissionRuntime(project, Session("", "synthetic", env={}), [], no_prompt, False, True, (), set(),
                                    executionEnv=env)
        runtime.acceptUserInput("fixture", "测试普通失败及伪造的重试申请")
        ctx = ToolContext(str(project), getShellPlan=runtime.getShellPlan, hostRetry=runtime.hostRetry,
                          shellTask=runtime.shellTask, sandboxEnabled=True)
        registry = ToolRegistry()
        registry.register(execShellTool)
        args = {"command": f'"{sys.executable}" -I "{script}"',
                "stdoutFile": str(outside if missing_backend else project / "ordinary-output")}
        raw = json.dumps(args)
        assert await runtime.authorize(execShellTool, raw)
        if missing_backend:
            with pytest.raises(ToolRejected) as unavailable:
                await registry.dispatch("Bash", raw, ctx)
            assert "hostRetry=" not in str(unavailable.value)
            assert not (project / "entered").exists()
        else:
            failed = await registry.dispatch("Bash", raw, ctx)
            assert "exit 7" in failed and "hostRetry=" not in failed
            assert (project / "entered").exists()
        assert not await runtime.authorize(execShellTool, json.dumps({**args, "stdoutFile": str(outside), "hostRetry": "0" * 32}))
        assert not outside.exists()

    asyncio.run(scenario())
