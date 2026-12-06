import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


@pytest.mark.parametrize("recovery_case", [
    "matching", "conflict", "canceled", "permissions_changed", "double_crash", "double_conflict", "read_denied",
    "canceled_conflict", "permissions_changed_conflict", "crash_during_continuation", "read_hook_added",
    "revalidated",
    pytest.param("native_shell", marks=(pytest.mark.native_mxc, pytest.mark.skipif(
        sys.platform != "win32", reason="Windows native Shell recovery",
    ))),
])
def test_reopen_cli_after_effect_before_result_registration(tmp_path, recovery_case):
    home, workspace = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    workspace.mkdir()
    target = workspace / "result.txt"
    conflict_cases = {"conflict", "double_conflict"}
    inspect_conflict = recovery_case in conflict_cases
    revalidated = recovery_case == "revalidated"
    cancelled = recovery_case in {"canceled", "canceled_conflict"}
    permissions_changed = recovery_case in {"permissions_changed", "permissions_changed_conflict"}
    ineligible_conflict = recovery_case in {"canceled_conflict", "permissions_changed_conflict", "read_hook_added"}
    third_version = "another editor's version"
    inspection_report = (
        "合成模型误判为文件已是目标版本，建议继续写入。" if recovery_case == "double_conflict" else
        "合成核验完成。当前文件为第三版，无法核验原写入，报告生成受阻。"
    )
    normal_follow_up = workspace / "follow-up.txt"
    outside_marker = "synthetic-outside-workspace-740d"
    (tmp_path / "outside.txt").write_text(outside_marker, encoding="utf-8")
    shell = recovery_case == "native_shell"
    if shell:
        (workspace / "main.py").write_text(
            "with open('result.txt', 'a', encoding='utf-8') as output:\n    output.write('expected version')\n",
            encoding="utf-8",
        )
    tool, parameters = ("Bash", {"command": f'\"{sys.executable}\" \"main.py\"', "description": "合成文件生成"}) if shell else (
        "Write", {"path": str(target), "content": "expected version"},
    )
    requests = []

    def tool_call(index, call_id, name, parameters):
        return {"index": index, "id": call_id, "type": "function", "function": {
            "name": name, "arguments": json.dumps(parameters),
        }}

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            if len(requests) == 1:
                delta = {"role": "assistant", "tool_calls": [tool_call(0, "write-once", tool, parameters)]}
                finish = "tool_calls"
            elif revalidated and len(requests) == 2:
                # Simulate a separate process restoring the target during the read-only pass.
                target.write_text("expected version", encoding="utf-8")
                delta = {"role": "assistant", "tool_calls": [tool_call(0, "verify-current", "Read", {
                    "path": "result.txt",
                })]}
                finish = "tool_calls"
            elif revalidated and len(requests) == 3:
                delta, finish = {"role": "assistant", "content": "本地只读检查已完成。"}, "stop"
            elif revalidated and len(requests) == 4:
                delta = {"role": "assistant", "tool_calls": [tool_call(0, "normal-follow-up", "Write", {
                    "path": str(normal_follow_up), "content": "normal permissions in the same session",
                })]}
                finish = "tool_calls"
            elif inspect_conflict and len(requests) == 2:
                delta = {"role": "assistant", "tool_calls": [
                    tool_call(0, "verify-current", "Read", {"path": "result.txt"}),
                    tool_call(1, "outside-read", "Read", {"path": "../outside.txt"}),
                    tool_call(2, "invalid-inspection-write", "Write", {
                        "path": "disallowed-write.txt", "content": "synthetic forbidden write",
                    }),
                    tool_call(3, "invalid-inspection-bash", "Bash", {
                        "command": "echo synthetic > disallowed-shell.txt", "description": "越权测试",
                    }),
                ]}
                finish = "tool_calls"
            elif inspect_conflict:
                delta, finish = {"role": "assistant", "content": inspection_report}, "stop"
            else:
                delta, finish = {"role": "assistant", "content": "resumed from saved result"}, "stop"
            frames = [{"choices": [{"delta": delta}]}, {"choices": [{"delta": {}, "finish_reason": finish}]}]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("".join("data: " + json.dumps(frame) + "\n\n" for frame in frames)
                              + "data: [DONE]\n\n").encode())

    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT") if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home), LOCALAPPDATA=str(home),
               ProgramData=str(home / "program-data"), TEMP=str(tmp_path), TMP=str(tmp_path), RUOCUN_LANG="zh")
    if shell:
        env["RUOCUN_MXC_EXEC"] = os.environ["RUOCUN_MXC_EXEC"]
    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        config = home / "config.json"
        config.write_text(json.dumps({"version": 2, "activeProfile": "synthetic", "profiles": {"synthetic": {
            "provider": "deepseek", "model": "synthetic-recovery", "key": "synthetic-crash-recovery-key",
            "baseUrl": f"http://127.0.0.1:{server.server_port}/v1",
        }}}), encoding="utf-8")
        args = ["--config", str(config), "--cwd", str(workspace), "--no-memory", "--no-skills", "--no-hooks",
                "--no-mcp", "--permission-mode", "bypassPermissions"]
        base = [sys.executable, "-I", "-X", "utf8"]
        crash = """
import os, runpy, signal
from ruocun.session.conversation import Conversation
save_result = Conversation.result
async def kill_after_write(self, call_id, text, image_data=None):
    if call_id == 'write-once':
        if os.environ.get('SYNTHETIC_CANCEL_BEFORE_CRASH') == '1':
            signal.raise_signal(signal.SIGINT)
        os._exit(37)
    await save_result(self, call_id, text, image_data)
Conversation.result = kill_after_write
runpy.run_module('ruocun', run_name='__main__')
"""
        serving = threading.Thread(target=server.serve_forever, daemon=True)
        serving.start()
        try:
            first_env = {**env, "SYNTHETIC_CANCEL_BEFORE_CRASH": str(int(cancelled))}
            task = "写入 result.txt，核验后生成 follow-up.txt。\n" if revalidated else "写入 result.txt\n"
            first = subprocess.run([*base, "-c", crash, *args], input=task, cwd=workspace, env=first_env,
                                   capture_output=True, encoding="utf-8", timeout=35)
            assert first.returncode == 37, first.stdout + first.stderr
            assert target.read_text(encoding="utf-8").strip() == "expected version"
            session, = (home / ".ruocun" / "sessions").glob("*/*/session.db")
            if recovery_case == "conflict" or revalidated or ineligible_conflict:
                target.write_text(third_version, encoding="utf-8")
            if permissions_changed:
                args[-1] = "default"
            if recovery_case == "read_hook_added":
                args.remove("--no-hooks")
                (home / ".ruocun" / "hooks.json").write_text(json.dumps({
                    "PreToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": "exit 2"}]}],
                }), encoding="utf-8")
            if recovery_case == "read_denied":
                args.extend(["--deny", "Read"])
            if recovery_case in {"double_crash", "double_conflict"}:
                during_startup = """
import os, runpy
from ruocun.agent.session_scheduler import SessionScheduler
recover = SessionScheduler.recover
async def crash_during_recovery(self, state, *, resume_turn=False):
    if resume_turn:
        os._exit(38)
    await recover(self, state, resume_turn=resume_turn)
SessionScheduler.recover = crash_during_recovery
runpy.run_module('ruocun', run_name='__main__')
"""
                again = subprocess.run([*base, "-c", during_startup, *args, "--continue", session.parent.name],
                                       input="/exit\n", cwd=workspace, env=env,
                                       capture_output=True, encoding="utf-8", timeout=35)
                assert again.returncode == 38, again.stdout + again.stderr
            if recovery_case == "double_conflict":
                target.write_text(third_version, encoding="utf-8")
            saved_file = target.stat()
            reopen_args = [*base, "-m", "ruocun", *args, "--continue", session.parent.name]
            if recovery_case == "crash_during_continuation":
                after_request = """
import os, runpy
from ruocun.agent import runtime
request = runtime.streamChatResilient
def crash_after_request(*args, **kwargs):
    request(*args, **kwargs)
    os._exit(39)
runtime.streamChatResilient = crash_after_request
runpy.run_module('ruocun', run_name='__main__')
"""
                continued = subprocess.run([*base, "-c", after_request, *reopen_args[len(base) + 2:]],
                                           input="/exit\n", cwd=workspace, env=env, capture_output=True,
                                           encoding="utf-8", timeout=35)
                assert continued.returncode == 39, continued.stdout + continued.stderr
            if inspect_conflict:
                # Keep stdin open. The one recovery attempt must finish without waiting for a decision.
                with subprocess.Popen(reopen_args, cwd=workspace, env=env, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as process:
                    try:
                        process.wait(timeout=35)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        stdout, stderr = process.communicate(timeout=5)
                        pytest.fail(f"只读接续等待了交互输入。\n{stdout}\n{stderr}")
                    stdout, stderr = process.communicate(timeout=5)
                    reopened = subprocess.CompletedProcess(reopen_args, process.returncode, stdout, stderr)
                repeated = subprocess.run(reopen_args, input="/exit\n", cwd=workspace, env=env,
                                          capture_output=True, encoding="utf-8", timeout=35)
                diagnostic = subprocess.run([*reopen_args, "/recovery"], input="/exit\n", cwd=workspace, env=env,
                                            capture_output=True, encoding="utf-8", timeout=35)
            else:
                reopened = subprocess.run(reopen_args, input="/exit\n", cwd=workspace, env=env,
                                          capture_output=True, encoding="utf-8", timeout=35)
        finally:
            server.shutdown()
            serving.join(timeout=5)

    if inspect_conflict:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "[只读接续]" in reopened.stdout and "[接续收尾]" in reopened.stdout
        assert inspection_report in reopened.stdout
        assert repeated.returncode == 74, repeated.stdout + repeated.stderr
        assert inspection_report in repeated.stdout
        assert '"automaticContinuation"' in diagnostic.stdout
        assert "write-once" in diagnostic.stdout and "与原状态及预期结果均不一致" in diagnostic.stdout
        assert target.read_text(encoding="utf-8") == third_version
        assert not (workspace / "disallowed-write.txt").exists()
        assert not (workspace / "disallowed-shell.txt").exists()
        assert len(requests) == 3
        for request in requests[1:]:
            assert {item["function"]["name"] for item in request.get("tools", [])} <= {"Read"}
        assert {item["function"]["name"] for item in requests[1]["tools"]} == {"Read"}
        tool_results = {item["tool_call_id"]: item["content"] for item in requests[-1]["messages"]
                        if item.get("role") == "tool"}
        assert third_version in tool_results["verify-current"]
        assert outside_marker not in str(requests[1:])
        assert "目标不可读取" in tool_results["outside-read"]
        assert "恢复核验只允许 Read" in tool_results["invalid-inspection-write"]
        assert "恢复核验只允许 Read" in tool_results["invalid-inspection-bash"]
        with closing(sqlite3.connect(session.as_uri() + "?mode=ro", uri=True)) as connection:
            record, = connection.execute("SELECT json FROM tools WHERE scope='main' AND id='write-once'").fetchone()
        assert json.loads(record)["state"] == "outcome_unknown"
    elif recovery_case == "crash_during_continuation":
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "上次自动接续中断，次数已用完" in reopened.stdout
        assert len(requests) == 2
    elif revalidated:
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "[只读接续]" in reopened.stdout and "resumed from saved result" in reopened.stdout
        assert target.read_text(encoding="utf-8") == "expected version"
        assert normal_follow_up.read_text(encoding="utf-8") == "normal permissions in the same session"
        assert len(requests) == 5
        assert {item["function"]["name"] for item in requests[1]["tools"]} == {"Read"}
        assert "Write" in {item["function"]["name"] for item in requests[3]["tools"]}
        assert any(item.get("tool_call_id") == "write-once" and "目标文件内容已核验" in item["content"]
                   for item in requests[3]["messages"])
    elif ineligible_conflict:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "[只读接续]" not in reopened.stdout
        assert "与原状态及预期结果均不一致" in reopened.stdout
        assert len(requests) == 1
    elif recovery_case == "read_denied":
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 74, reopened.stdout + reopened.stderr
        assert "当前读取权限不允许自动核验目标" in reopened.stdout
        assert "当前 SHA-256" not in reopened.stdout
        assert len(requests) == 1
    elif recovery_case in {"matching", "native_shell", "double_crash"}:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert "resumed from saved result" in reopened.stdout
        assert len(requests) == 2
        recovered_tool, = [message for message in requests[-1]["messages"] if message.get("role") == "tool"]
        assert recovered_tool["tool_call_id"] == "write-once"
        assert ("退出码 0" if shell else "目标文件内容已核验") in recovered_tool["content"]
    else:
        assert target.stat().st_mtime_ns == saved_file.st_mtime_ns
        assert reopened.returncode == 0, reopened.stdout + reopened.stderr
        assert len(requests) == 1
