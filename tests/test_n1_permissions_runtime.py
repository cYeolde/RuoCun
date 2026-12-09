"""Source index/settings/gate/path assembly and commands /plan, adapted for D09."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import ruocun
from ruocun.config.compat import Compatibility, CompatibilitySource
from ruocun.config.trust import addTrusted
from ruocun.permissions.runtime import createPermissionRuntime
from ruocun.permissions.settings import emptyPermissions
from ruocun.session.session import Session
from ruocun.tools.schema import objectSchema
from ruocun.tools.tool_batch import BatchCall
from ruocun.tools.types import Tool, ToolContext, ToolRejected
from ruocun.tools.write_file import writeFileTool


async def unused(args, ctx):
    return ""


WRITE = Tool("Write", "", objectSchema({}, []), "write", unused)
READ = Tool("Read", "", objectSchema({}, []), "read", unused)


def test_legacy_blanket_approval_cannot_write_an_external_file(tmp_path):
    async def scenario():
        project = tmp_path / "project"
        records = project / ".ruocun/approvals.json"
        records.parent.mkdir(parents=True)
        records.write_text('["external-read", "external-write"]', encoding="utf-8")
        runtime = await createPermissionRuntime(
            project, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), unused, interactive=False, executionEnv={}, env={},
        )
        ctx = ToolContext(str(project), approveExternalWrite=runtime.approveExternalWrite)
        target = tmp_path / "report.txt"
        with pytest.raises(ToolRejected):
            await writeFileTool.handler({"path": str(target), "content": "synthetic"}, ctx)
        assert not target.exists()
        assert not await runtime.approveExternalRead(str(target))
        assert records.read_text(encoding="utf-8") == '["external-read", "external-write"]'

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native session runtime")
def test_cli_honors_original_user_destination_in_headless_task(tmp_path):
    from test_project_memory_cli import model, tool_call

    project, home = tmp_path / "project", tmp_path / "home"
    project.mkdir()
    home.mkdir()
    target = tmp_path / "report.txt"
    def reply(body, number):
        if number == 1:
            return tool_call("TodoWrite", {"todos": [{"content": "写入报告", "status": "in_progress"}]}, number)
        if number == 2:
            return tool_call("Write", {"path": str(target), "content": "synthetic result"}, number)
        return {"content": "完成。"}
    with model(reply) as (url, wire):
        profile = home / "profile.json"
        profile.write_text(json.dumps({"version": 2, "activeProfile": "local", "profiles": {"local": {
            "provider": "openai", "baseUrl": url, "model": "glm-5.3-flash", "key": "synthetic-key"}}}), encoding="utf-8")
        env = {key: value for key, value in os.environ.items() if key.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP"}}
        env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
                   ProgramData=str(home / "managed"), RUOCUN_DECK="0", RUOCUN_USE_KEYCHAIN="0")
        source = str(Path(ruocun.__file__).resolve().parents[1])
        bootstrap = "import sys; sys.path.insert(0,sys.argv.pop(1)); from ruocun.cli import main; raise SystemExit(main())"
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", bootstrap, source,
            "--config", str(profile), "--cwd", str(project), "--permission-mode", "auto", "--no-mcp", "--no-hooks",
            "--no-skills", "--no-memory", "--", f"把测试报告新建到 `{target}`。"],
            env=env, cwd=project, capture_output=True, encoding="utf-8", timeout=40)
    assert result.returncode == 0, result.stdout + result.stderr
    assert target.exists(), (result.stdout, [
        msg.get("content") for request in wire for msg in request["messages"] if msg.get("role") == "tool"])
    assert target.read_text(encoding="utf-8") == "synthetic result"
    assert not list(home.rglob("task-permissions.json"))


def test_report_delivery_requires_direct_action_and_verified_targets(tmp_path):
    async def scenario():
        project, delivery = tmp_path / "project", tmp_path / "交付"
        project.mkdir()
        delivery.mkdir()
        runtime = await createPermissionRuntime(project, tmp_path / "user", Compatibility(1, ()),
            Session("", "fixture", env={}), emptyPermissions(), unused, interactive=False, executionEnv={}, env={})
        ctx = ToolContext(str(project), approveExternalWrite=runtime.approveExternalWrite,
                          onFileWritten=runtime.recordFileWrite)
        first = delivery / "周报.md"
        for index, text in enumerate((f"不要把测试报告新建到 {first}", f"能否把测试报告新建到 {first}？",
                                     f"讨论把测试报告新建到 {first}", f"如果批准，就把测试报告新建到 {first}")):
            runtime.acceptUserInput(f"no-{index}", text)
            assert not await runtime.approveExternalWrite(str(first))
        runtime.acceptUserInput("single", f"把测试报告新建到 {first}")
        await writeFileTool.handler({"path": str(first), "content": "synthetic"}, ctx)
        assert await runtime.approveExternalRead(str(first))
        runtime.acceptUserInput("replace", f"把测试报告新建到 {first}")
        assert not await runtime.approveExternalWrite(str(first))
        runtime.acceptUserInput("missing", f"把两份报告导出到 {delivery / 'missing'}")
        assert not await runtime.approveExternalWrite(str(delivery / "missing" / "a.md"))
        runtime.acceptUserInput("several", f"把两份报告导出到 {delivery}")
        assert not await runtime.approveExternalWrite(str(first))
        for name in ("甲.md", "乙.md"):
            output = delivery / name
            await writeFileTool.handler({"path": str(output), "content": "synthetic"}, ctx)
            assert await runtime.approveExternalRead(str(output))
        assert not await runtime.approveExternalWrite(str(delivery / "第三份.md"))
        assert not await runtime.approveExternalWrite(str(tmp_path / "other.md"))
    asyncio.run(scenario())


@pytest.mark.parametrize("attached", [True, False], ids=["terminal", "pipe"])
def test_one_shot_cli_waits_for_its_current_terminal_only(tmp_path, attached):
    from test_project_memory_cli import model, tool_call

    project, home, target = tmp_path / "work", tmp_path / "account", tmp_path / "report.txt"
    project.mkdir()
    home.mkdir()
    def reply(_body, index):
        if index == 1:
            return tool_call("TodoWrite", {"todos": [{"content": "写出报告", "status": "in_progress"}]}, index)
        if index == 2:
            return tool_call("Write", {"path": str(target), "content": "approved output"}, index)
        return {"content": "完成。"}

    async def scenario(url):
        config = home / "profile.json"
        config.write_text(json.dumps({"version": 2, "activeProfile": "local", "profiles": {"local": {
            "provider": "openai", "baseUrl": url, "model": "glm-5.3-flash", "key": "synthetic-key"}}}), encoding="utf-8")
        env = {key: value for key, value in os.environ.items() if key.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "TEMP", "TMP"}}
        env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
                   ProgramData=str(home / "managed"), RUOCUN_DECK="0", RUOCUN_USE_KEYCHAIN="0")
        source = str(Path(ruocun.__file__).resolve().parents[1])
        bootstrap = ("import sys; sys.path.insert(0,sys.argv.pop(1)); "
                     + ("sys.stdin.isatty=lambda: True; " if attached else "")
                     + "from ruocun.cli import main; raise SystemExit(main())")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-X", "utf8", "-c", bootstrap, source, "--config", str(config), "--cwd", str(project),
            "--permission-mode", "auto", "--no-skills", "--no-mcp", "--no-memory", "--no-hooks", "--", "整理报告",
            cwd=project, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            if attached:
                async with asyncio.timeout(12):
                    while True:
                        line = await process.stderr.readline()
                        assert line, "当前终端未收到审批"
                        if "需要批准" in line.decode("utf-8"):
                            assert target.name in line.decode("utf-8")
                            break
                assert process.returncode is None and not target.exists()
            stdout, stderr = await asyncio.wait_for(process.communicate(b"y\n"), 12)
            assert process.returncode == 0, (stdout, stderr)
            if attached:
                assert target.read_text(encoding="utf-8") == "approved output"
            else:
                assert not target.exists() and "需要批准" not in stderr.decode("utf-8")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    with model(reply) as (url, _requests):
        asyncio.run(scenario(url))


def test_explicit_file_request_retries_within_task_and_expires_for_child(tmp_path):
    async def scenario():
        project = tmp_path / "project"
        project.mkdir()
        first, neighbor = tmp_path / "output.txt", tmp_path / "other.txt"
        runtime = await createPermissionRuntime(
            project, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), unused, interactive=False, executionEnv={}, env={},
        )
        runtime.acceptUserInput("one", f"请写入文件 `{first}`。")
        ctx = ToolContext(str(project), approveExternalWrite=runtime.approveExternalWrite,
                          onFileWritten=runtime.recordFileWrite)
        assert not await runtime.approveExternalRead(str(first))
        await writeFileTool.handler({"path": str(first), "content": "synthetic"}, ctx)
        assert first.read_text(encoding="utf-8") == "synthetic"
        assert await runtime.approveExternalRead(str(first))
        first.write_text("updated outside this task", encoding="utf-8")
        assert not await runtime.approveExternalRead(str(first))
        assert not await runtime.approveExternalWrite(str(neighbor))
        runtime.acceptUserInput("two", "请重试")
        child = runtime.forAgent(project, Session("", "fixture", env={}), "auto")
        assert await child.approveExternalWrite(str(first))
        runtime.acceptUserInput("three", f"只讨论这个文件的名字 `{first}`")
        assert not await runtime.approveExternalWrite(str(first))
        assert not await child.approveExternalWrite(str(first))

    asyncio.run(scenario())


def test_declined_workspace_write_applies_to_edit_without_second_prompt(tmp_path):
    async def scenario():
        prompts = []
        async def prompt(batch):
            prompts.extend(item["id"] for item in batch)
            return {item["id"]: "deny" for item in batch}
        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            {**emptyPermissions(), "defaultMode": "default"}, unused, approvalPrompt=prompt,
            interactive=True, executionEnv={}, env={},
        )
        runtime.acceptUserInput("request", "先检查源码")
        assert not await runtime.authorize(WRITE, '{"path":"example.py"}')
        from ruocun.tools.edit_file import editFileTool
        assert not await runtime.authorize(editFileTool, '{"path":"example.py"}')
        assert prompts == ["tool"]
        assert await runtime.authorize(READ, '{"path":"example.py"}')
    asyncio.run(scenario())


def test_declined_mcp_request_cannot_repeat_in_the_same_task(tmp_path):
    async def scenario():
        prompted = []
        async def prompt(batch):
            prompted.extend(item["id"] for item in batch)
            return {item["id"]: "deny" for item in batch}
        runtime = await createPermissionRuntime(tmp_path, tmp_path / "config", Compatibility(1, ()),
            Session("", "fixture", env={}), emptyPermissions(), unused, interactive=True, approvalPrompt=prompt,
            executionEnv={}, env={})
        runtime.acceptUserInput("one", "处理合成草稿")
        mcp = Tool("mcp__fixture__send", "", objectSchema({}, []), "network", unused)
        async def invoke(label, raw):
            return (await runtime.authorizeBatch([BatchCall(label, mcp, raw)]))[label]
        assert not await invoke("first", '{"recipient":"alice","text":"hello"}')
        assert not await invoke("same", '{"text":"hello", "recipient":"alice"}')
        assert not await invoke("other", '{"recipient":"bob","text":"hello"}')
        assert prompted == ["first", "other"]
        runtime.acceptUserInput("two", "开始新的工作")
        assert not await invoke("new", '{"text":"hello","recipient":"alice"}')
        assert prompted == ["first", "other", "new"]
    asyncio.run(scenario())


def test_external_hook_cannot_override_the_users_file_approval_policy(tmp_path):
    async def scenario():
        calls = []
        async def prompt(batch):
            calls.extend(req["id"] for req in batch)
            return {req["id"]: "deny" for req in batch}
        rules = {**emptyPermissions(), "defaultMode": "auto", "ask": ["Read(review.txt)"],
                 "deny": ["Read(private.txt)"], "allow": ["Read(allowed.txt)"]}
        runtime = await createPermissionRuntime(tmp_path, tmp_path / "config", Compatibility(1, ()),
            Session("", "fixture", env={}), rules, unused, interactive=True, approvalPrompt=prompt, executionEnv={}, env={})
        runtime.acceptUserInput("one", "阅读项目资料")
        async def classifier(_name, _raw, _messages):
            return True
        runtime.bindClassifier(classifier, lambda: [])
        assert await runtime.authorizeBatch([BatchCall(name, READ, json.dumps({"path": name + ".txt"}), "allow")
            for name in ("review", "private", "allowed")]) == {"review": False, "private": False, "allowed": True}
        assert calls == ["review"]
    asyncio.run(scenario())


def test_declined_bound_connector_target_wins_over_an_earlier_pending_reply(tmp_path):
    async def scenario():
        waiting, finish = asyncio.Event(), asyncio.Event()
        prompts = []
        async def prompt(batch):
            request, = batch
            prompts.append(request["id"])
            if request["id"] == "pending":
                waiting.set()
                await finish.wait()
                return {"pending": "always"}
            return {request["id"]: "deny"}
        runtime = await createPermissionRuntime(tmp_path, tmp_path / "config", Compatibility(1, ()),
            Session("", "fixture", env={}), emptyPermissions(), unused, interactive=True, approvalPrompt=prompt,
            executionEnv={}, env={})
        runtime.acceptUserInput("one", "查看合成服务的模板")
        tool = Tool("mcp__fixtures__get_prompt", "", {}, "network", unused, approvalScope="bound-get-prompt")
        def query(id, target, tone):
            return runtime.authorizeBatch([BatchCall(id, tool, json.dumps({"name": target, "arguments": {"tone": tone}}))])
        first = asyncio.create_task(query("pending", "report", "brief"))
        await asyncio.wait_for(waiting.wait(), 2)
        assert await query("declined", "report", "full") == {"declined": False}
        finish.set()
        assert await first == {"pending": False}
        assert await query("repeat", "report", "other") == {"repeat": False}
        assert await query("different", "summary", "brief") == {"different": False}
        assert prompts == ["pending", "declined", "different"]
        assert not any("mcp__fixtures" in rule for rule in runtime.getRules()["allow"])
    asyncio.run(scenario())


def test_pending_external_file_approval_cannot_undo_a_current_refusal(tmp_path):
    async def scenario():
        waiting, finish = asyncio.Event(), asyncio.Event()
        entered = False
        async def prompt(requests):
            nonlocal entered
            if entered:
                return {"extw": "deny"}
            entered = True
            waiting.set()
            await finish.wait()
            return {"extw": "always"}
        project = tmp_path / "project"
        project.mkdir()
        runtime = await createPermissionRuntime(project, tmp_path / "config", Compatibility(1, ()),
            Session("", "fixture", env={}), emptyPermissions(), unused, interactive=True, approvalPrompt=prompt,
            executionEnv={}, env={})
        runtime.acceptUserInput("one", "检查项目")
        target = str(tmp_path / "other.txt")
        first = asyncio.create_task(runtime.approveExternalWrite(target))
        await asyncio.wait_for(waiting.wait(), 2)
        assert not await runtime.approveExternalWrite(target)
        finish.set()
        assert not await first
        assert not runtime.approvalsFile.exists()
    asyncio.run(scenario())


def test_concurrent_approvals_keep_the_actual_source_in_the_session_audit(tmp_path):
    async def scenario():
        waiting, answered = asyncio.Event(), asyncio.Event()

        async def prompt(requests):
            waiting.set()
            await answered.wait()
            return {req["id"]: "once" for req in requests}

        runtime = await createPermissionRuntime(tmp_path, tmp_path / "config", Compatibility(1, ()),
            Session("", "fixture", env={}), {**emptyPermissions(), "ask": ["HumanCheck"]}, unused,
            interactive=True, approvalPrompt=prompt, executionEnv={}, env={})
        runtime.bindAudit(tmp_path / "session", {})
        runtime.acceptUserInput("one", "审查项目内的合成材料")
        async def classify(_name, _raw, _messages):
            return True
        runtime.bindClassifier(classify, lambda: [])
        def call(name):
            return BatchCall(name, Tool(name, "", objectSchema({}, []), "write", unused), "{}")
        first = asyncio.create_task(runtime.authorizeBatch([call("LocalCheck"), call("HumanCheck")]))
        await asyncio.wait_for(waiting.wait(), 2)
        assert await runtime.authorizeBatch([call("OtherCheck")]) == {"OtherCheck": True}
        answered.set()
        assert await first == {"LocalCheck": True, "HumanCheck": True}
        log = (tmp_path / "session" / "perm-trace.jsonl").read_text(encoding="utf-8").splitlines()
        assert {event["tool"]: event["source"] for event in map(json.loads, log)} == {
            "LocalCheck": "classifier", "HumanCheck": "human", "OtherCheck": "classifier"}
    asyncio.run(scenario())


def test_persistent_exact_approval_is_owned_by_the_user_and_workspace(tmp_path):
    async def scenario():
        actor, neighbor = tmp_path / "project", tmp_path / "neighbor"
        actor.mkdir()
        neighbor.mkdir()
        target = tmp_path / "report.txt"
        untrusted = actor / ".ruocun/approvals.json"
        untrusted.parent.mkdir()
        untrusted.write_text(json.dumps(["file-write:" + os.path.normcase(str(target))]), encoding="utf-8")
        calls = []
        async def prompt(batch):
            calls.extend(req["id"] for req in batch)
            return {req["id"]: "always" for req in batch}
        async def open_project(project, interactive=False):
            return await createPermissionRuntime(
                project, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
                emptyPermissions(), unused, approvalPrompt=prompt, interactive=interactive, executionEnv={}, env={},
            )
        first = await open_project(actor)
        assert not await first.approveExternalWrite(str(target))
        first = await open_project(actor, True)
        assert await first.approveExternalWrite(str(target)) and calls == ["extw"]
        returned = await open_project(actor)
        assert await returned.approveExternalWrite(str(target))
        assert not await returned.approveExternalWrite(str(target.with_suffix(".md")))
        assert not await (await open_project(neighbor)).approveExternalWrite(str(target))
        returned.acceptUserInput("record", f"请写入文件 `{returned.approvalsFile}`。")
        assert not await returned.approveExternalWrite(str(returned.approvalsFile))
        assert not await returned.authorize(WRITE, json.dumps({"path": str(returned.approvalsFile)}))
    asyncio.run(scenario())


def test_spawned_agent_cannot_request_more_privilege_or_follow_parent_into_next_task(tmp_path):
    from ruocun.agent.agent_defs import AgentDefinition
    from ruocun.agent.run_agent import prepareAgentRun
    from ruocun.tools.agent import AgentRequest
    from ruocun.tools.registry import ToolRegistry

    async def scenario():
        project = tmp_path / "project"
        project.mkdir()
        session = Session("fixture", "synthetic", env={})
        parent = await createPermissionRuntime(project, tmp_path / "config", Compatibility(1, ()), session,
            emptyPermissions(), unused, interactive=False, executionEnv={}, env={})
        ctx = ToolContext(str(project), approveExternalWrite=parent.approveExternalWrite)
        registry = ToolRegistry()
        registry.register(writeFileTool)
        a, b = tmp_path / "a.txt", tmp_path / "b.txt"
        parent.acceptUserInput("first", f"请写入文件 `{a}`。")
        child = prepareAgentRun(session, ctx, registry, parent, {"model": session.model},
            AgentRequest(task=f"写入 {b}", mode="bypassPermissions"),
            AgentDefinition("general-purpose", "child", tools=("Write",)), env={})
        assert child.permission.getMode() == "auto"
        assert await child.ctx.approveExternalWrite(str(a))
        assert not await child.ctx.approveExternalWrite(str(b))
        parent.acceptUserInput("second", f"请写入文件 `{b}`。")
        assert not await child.ctx.approveExternalWrite(str(b))
        assert not await child.ctx.approveExternalWrite(str(a))
    asyncio.run(scenario())


def test_managed_and_local_permission_files_require_the_user_command(tmp_path):
    async def scenario():
        project, user, managed = tmp_path / "project", tmp_path / "user", tmp_path / "managed"
        project.mkdir()
        imported = project / "import" / "site.json"
        source = CompatibilitySource("fixture", "user", "settings", str(imported))
        runtime = await createPermissionRuntime(project, user, Compatibility(1, (source,)), Session("", "test", env={}),
            {**emptyPermissions(), "allow": ["Write", "Edit"]}, unused, interactive=False, projectTrusted=True,
            executionEnv={}, env={"ProgramData": str(managed)})
        targets = [project / ".ruocun/settings.json", project / ".ruocun/settings.local.json", user / "settings.json",
                   imported, imported.parent]
        if sys.platform == "win32":
            targets.append(managed / "RuoCun/managed-settings.json")
        child = runtime.forAgent(project / "sub", Session("", "test", env={}), "auto")
        for target in targets:
            runtime.acceptUserInput(str(target), f"请写入文件 `{target}`。")
            raw = json.dumps({"path": str(target)})
            assert not await runtime.authorize(WRITE, raw)
            assert not await child.authorize(WRITE, raw)
            assert not await runtime.approveExternalWrite(str(target))
        assert await runtime.authorize(WRITE, '{"path":"normal.txt"}')
        from ruocun.tools.exec_shell import execShellTool
        assert await runtime.authorize(execShellTool, '{"command":"echo synthetic"}')
        plan = runtime.getShellPlan("echo synthetic", str(project))
        assert {os.path.normcase(str(path)) for path in targets if path != imported.parent}.issubset(
            set(plan.protectedSettings))
        await runtime.command("/permissions add deny Write(normal.txt)")
        assert not await runtime.authorize(WRITE, '{"path":"normal.txt"}')
        assert (project / ".ruocun/settings.local.json").is_file()
    asyncio.run(scenario())


def test_interrupted_task_restores_only_for_explicit_continuation_with_accepted_evidence(tmp_path):
    from ruocun.session.contract import AcceptedInput
    from ruocun.session.inputs import packQueuedInput
    async def scenario():
        project, session_dir, target = tmp_path / "project", tmp_path / "session", tmp_path / "report.txt"
        project.mkdir()
        async def fresh():
            return await createPermissionRuntime(project, tmp_path / "config", Compatibility(1, ()),
                Session("", "fixture", env={}), emptyPermissions(), unused, interactive=False, executionEnv={}, env={})
        text = f"请写入文件 `{target}`。"
        ledger = [AcceptedInput("one", 1, packQueuedInput(text), (), "consumed")]
        first = await fresh()
        first.bindTaskRecovery(session_dir)
        first.acceptUserInput("one", text)
        checkpoint = session_dir / "task-permissions.json"
        synthetic = await fresh()
        synthetic.bindTaskRecovery(session_dir, ledger)
        synthetic.acceptUserInput("loop", "继续")
        assert not await synthetic.approveExternalWrite(str(target))
        first.acceptUserInput("unrelated", "重建合成测试现场")
        first.acceptUserInput("one", text)
        ledger = [AcceptedInput("one", 1, packQueuedInput(text, human=True), (), "consumed")]
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        neighbor = target.with_suffix(".md")
        saved["allowed"].append([os.path.normcase(str(neighbor)), True, False])
        checkpoint.write_text(json.dumps(saved), encoding="utf-8")
        reopened = await fresh()
        reopened.bindTaskRecovery(session_dir, ledger)
        assert not await reopened.approveExternalWrite(str(target))
        reopened.acceptUserInput("two", "继续")
        assert await reopened.approveExternalWrite(str(target))
        assert not await reopened.approveExternalWrite(str(target.with_suffix(".md")))
        reopened.endTask()
        after_completion = await fresh()
        after_completion.bindTaskRecovery(session_dir, ledger)
        after_completion.acceptUserInput("three", "重试")
        assert not await after_completion.approveExternalWrite(str(target))
        first = await fresh()
        first.bindTaskRecovery(session_dir)
        first.acceptUserInput("one", text)
        mismatched = await fresh()
        mismatched.bindTaskRecovery(session_dir, [AcceptedInput("one", 1, packQueuedInput("其他任务"), (), "consumed")])
        mismatched.acceptUserInput("four", "继续")
        assert not await mismatched.approveExternalWrite(str(target))
    asyncio.run(scenario())


def test_managed_shell_rejects_legacy_bypass_even_when_tools_are_allowed(tmp_path):
    async def scenario():
        requests = []

        async def prompt(batch):
            requests.extend(batch)
            return {item["id"]: "always" for item in batch}

        bash = Tool("Bash", "", objectSchema({}, []), "exec", unused)
        runtime = await createPermissionRuntime(
            tmp_path, tmp_path / "user", Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), unused, interactive=True, yolo=True, approvalPrompt=prompt,
            env={"ProgramData": str(tmp_path / "program")},
        )
        raw = json.dumps({"command": "echo synthetic", "dangerouslyDisableSandbox": True})
        for call_id in ("first", "second"):
            assert await runtime.authorizeBatch([BatchCall(call_id, bash, raw, "allow")]) == {call_id: False}
        assert await runtime.authorizeBatch([BatchCall("denied", bash, raw, "deny")]) == {"denied": False}
        assert not requests

    asyncio.run(scenario())


def write(file, permissions):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"permissions": permissions, "other": "keep"}), encoding="utf-8")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows private settings ACL")
def test_remove_user_rule_preserves_unmanaged_settings(tmp_path):
    user = tmp_path / "user"
    path = user / "settings.json"
    write(path, {"allow": ["Read(example.txt)"]})
    before = path.read_bytes()

    async def scenario():
        runtime = await createPermissionRuntime(
            tmp_path / "project", user, Compatibility(1, ()), Session("", "fixture", env={}),
            emptyPermissions(), unused, interactive=False, env={"ProgramData": str(tmp_path / "program")},
        )
        assert "Read(example.txt)" in await runtime.command("/permissions list")
        result = await runtime.command("/permissions remove allow Read(example.txt)")
        assert "未确认" in result
        assert "Read(example.txt)" in await runtime.command("/permissions list")
        assert path.read_bytes() == before

    asyncio.run(scenario())


def test_d09_tiers_trust_and_readonly_sources(tmp_path):
    async def scenario():
        cwd, user, program = tmp_path / "project", tmp_path / "user", tmp_path / "program"
        cwd.mkdir()
        native = [user / "settings.json", cwd / ".ruocun/settings.json", cwd / ".ruocun/settings.local.json", program / "RuoCun/managed-settings.json"]
        compatible = [tmp_path / (name + ".json") for name in ("olduser", "oldproject", "oldlocal", "oldmanaged")]
        sources = []
        for index, (old, current) in enumerate(zip(compatible, native)):
            write(old, {"allow": [f"Read(old{index})"], "defaultMode": "auto"})
            write(current, {"allow": [f"Read(native{index})"], "defaultMode": "default"})
            sources.append(CompatibilitySource(str(index), "user" if index == 0 else "managed" if index == 3 else "project", "settings_local" if index == 2 else "settings", str(old), str(cwd) if index in (1, 2) else None))
        before = {p: p.read_bytes() for p in compatible}
        async def ask(prompt):
            return "n"
        cli = {**emptyPermissions(), "allow": ["Read(cli)"], "defaultMode": "plan"}
        runtime = await createPermissionRuntime(cwd, user, Compatibility(1, tuple(sources)), Session("", "fixture", env={}), cli, ask, interactive=False, env={"ProgramData": str(program)})
        assert runtime.getMode() == "default"  # managed native > CLI plan
        assert runtime.getRules()["allow"] == ["Read(old0)", "Read(native0)", "Read(cli)", "Read(old3)", "Read(native3)"]
        assert "信任" in runtime.sourceStates["1"]
        await addTrusted(cwd, userRoot=user)
        runtime = await createPermissionRuntime(cwd, user, Compatibility(1, tuple(sources)), Session("", "fixture", env={}), cli, ask, interactive=False, env={"ProgramData": str(program)})
        review = await runtime.command("/permissions review")
        assert "Read(old1)" in review
        await runtime.command(review.splitlines()[-1])
        assert runtime.getRules()["allow"] == ["Read(old0)", "Read(native0)", "Read(old1)", "Read(native1)", "Read(old2)", "Read(native2)", "Read(cli)", "Read(old3)", "Read(native3)"]
        assert "覆盖" in runtime.sourceStates["0"]
        assert "只读" in await runtime.command("/permissions remove allow Read(old0)")
        await runtime.command("/permissions add deny Write(locked.txt)")
        assert json.loads(native[2].read_text(encoding="utf-8"))["other"] == "keep"
        assert "Write(locked.txt)" in runtime.getRules()["deny"]
        assert before == {p: p.read_bytes() for p in compatible}
    asyncio.run(scenario())


def test_final_args_remember_and_external_paths(tmp_path):
    async def scenario():
        cwd, user = tmp_path / "project", tmp_path / "user"
        cwd.mkdir()
        prompts, answers = [], iter(["a", "y", "y"])
        async def ask(prompt):
            prompts.append(prompt)
            return next(answers)
        cli = {**emptyPermissions(), "defaultMode": "default", "deny": ["Write(locked.txt)"], "additionalDirectories": [str(tmp_path / "extra")]}
        readonly = tmp_path / "skills"
        runtime = await createPermissionRuntime(cwd, user, Compatibility(1, ()), Session("", "fixture", env={}), cli, ask, interactive=True, env={"ProgramData": str(tmp_path / "program")}, readOnlyRoots=(readonly,))
        assert not await runtime.authorize(WRITE, '{"path":"locked.txt"}')
        assert prompts == []
        assert await runtime.authorize(WRITE, '{"path":"safe.txt","content":"synthetic"}')
        assert "Write(safe.txt)" in json.loads((cwd / ".ruocun/settings.local.json").read_text(encoding="utf-8"))["permissions"]["allow"]
        assert await runtime.authorize(WRITE, '{"path":"safe.txt","content":"synthetic"}')
        assert len(prompts) == 1
        assert await runtime.approveExternalRead(str(readonly / "resource.md"))
        assert await runtime.approveExternalRead(str(tmp_path / "extra/data.txt"))
        assert await runtime.approveExternalWrite(str(tmp_path / "extra/data.txt"))
        assert await runtime.approveExternalWrite(str(readonly / "resource.md"))
        assert await runtime.approveExternalWrite(str(readonly / "resource.md"))
        assert len(prompts) == 2  # same-call preflight and handler share once
        assert await runtime.authorize(READ, '{"path":"safe.txt"}')
        assert await runtime.approveExternalWrite(str(readonly / "resource.md"))
        assert len(prompts) == 3
    asyncio.run(scenario())


def test_agent_permissions_keep_modes_transcripts_and_approvals_separate(tmp_path):
    async def scenario():
        parent_dir, child_dir = tmp_path / "parent", tmp_path / "child"
        parent_dir.mkdir()
        child_dir.mkdir()
        parent_session = Session("父级系统提示", "fixture", env={})
        parent_session.messages.append({"role": "user", "content": "父级消息"})
        child_session = Session("子代理系统提示", "fixture", env={})
        child_session.messages.append({"role": "user", "content": "子代理任务"})
        received, prompted = [], []

        async def classify(_tool, _args, messages):
            received.append(messages)
            return True

        async def prompt(requests):
            prompted.extend(item["id"] for item in requests)
            return {item["id"]: "always" for item in requests}

        parent = await createPermissionRuntime(
            parent_dir, tmp_path / "user", Compatibility(1, ()), parent_session,
            {**emptyPermissions(), "defaultMode": "default"},
            unused, interactive=True, approvalPrompt=prompt, executionEnv={},
            env={"ProgramData": str(tmp_path / "program")},
        )
        parent.bindClassifier(classify, lambda: parent_session.messages)
        parent.acceptUserInput("request", "已接纳的父级委派")
        calls = [BatchCall("write", WRITE, '{"path":"a.ts"}'), BatchCall("read", READ, '{"path":"a.ts"}')]
        assert parent.gate.decide("Write", calls[0].raw_args, WRITE) == "ask"
        parent.setDeckMode("bypassPermissions")
        for mode, write_allowed in (("auto", True), ("bypassPermissions", True), ("plan", False)):
            child = parent.forAgent(child_dir, child_session, mode)
            assert child.getMode() == mode
            assert await child.authorizeBatch(calls) == {"write": write_allowed, "read": True}
        assert parent.getMode() == "bypassPermissions" and not prompted

        audit = Tool("LocalAudit", "", objectSchema({}, []), "write", unused)
        classification_call = BatchCall("classify", audit, '{"path":"classify.txt"}')
        child = parent.forAgent(child_dir, child_session, "auto")
        assert await child.authorizeBatch([classification_call]) == {"classify": True}
        assert received[-1] == [{"role": "user", "content": "已接纳的父级委派", "acceptedInput": "request"}]
        assert child.gate.lastApprovalSource("classify") == "classifier"
        assert parent.gate.lastApprovalSource("classify") is None
        parent.setDeckMode("auto")
        assert await parent.authorizeBatch([classification_call]) == {"classify": True}
        assert received[-1] == [{"role": "user", "content": "已接纳的父级委派", "acceptedInput": "request"}]

        default_child = parent.forAgent(child_dir, child_session, "default")
        remember_call = BatchCall("remember", WRITE, '{"path":"remembered.txt"}')
        assert await default_child.authorizeBatch([remember_call]) == {"remember": True}
        assert prompted == ["remember"]
        rule = "Write(remembered.txt)"
        assert rule in default_child.getRules()["allow"]
        assert rule not in parent.getRules()["allow"]
        stored = json.loads((child_dir / ".ruocun/settings.local.json").read_text(encoding="utf-8"))
        assert rule in stored["permissions"]["allow"]
        assert not (parent_dir / ".ruocun/settings.local.json").exists()
        sibling = parent.forAgent(child_dir, child_session, "default")
        assert sibling.gate.lastApprovalSource("remember") is None

    asyncio.run(scenario())


def test_mode_commands_follow_source_toggle(tmp_path):
    async def scenario():
        async def ask(prompt):
            raise AssertionError("query/mode commands must not ask")
        session = Session("", "fixture", env={})
        runtime = await createPermissionRuntime(tmp_path, tmp_path / "user", Compatibility(1, ()), session, emptyPermissions(), ask, interactive=False, env={"ProgramData": str(tmp_path / "program")})
        assert runtime.getMode() == "auto"
        assert not runtime.isMutatingCommand("/mode")
        assert not runtime.isMutatingCommand("/permissions list")
        assert not runtime.isMutatingCommand("/permissions add")
        assert not runtime.isMutatingCommand("/permissions add allow")
        assert not runtime.isMutatingCommand("/permissions add nope rule")
        assert not runtime.isMutatingCommand("/permissions remove allow")
        assert runtime.isMutatingCommand("/permissions add allow Read(a.txt)")
        assert runtime.isMutatingCommand("/permissions remove deny Bash(rm:*)")
        assert runtime.isMutatingCommand("/plan")
        await runtime.command("/plan")
        assert runtime.getMode() == session.mode == "plan"
        await runtime.command("/plan")
        assert runtime.getMode() == "auto" and session.mode == "normal"
        await runtime.command("/mode default")
        assert runtime.getMode() == "default"
        runtime.setMode("plan")
        assert runtime.getMode() == "plan"
        runtime.setMode("normal")
        assert runtime.getMode() == "default"  # 批准后恢复进入规划前的模式。
        await runtime.command("/bypass")
        assert runtime.getMode() == "bypassPermissions"
        await runtime.command("/yolo")
        assert runtime.getMode() == "auto"
        assert not await runtime.approveExternalWrite(str(tmp_path.parent / "external.txt"))
        assert await runtime.command("/unrelated") is None
    asyncio.run(scenario())
