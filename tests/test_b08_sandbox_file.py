"""File sandbox routing and explicit startup selection of the isolation boundary."""

import asyncio
import os
import threading

import pytest


def test_legacy_settings_cannot_disable_an_explicitly_selected_native_sandbox():
    from ruocun.platform.sandbox import sandboxSpawn

    for platform, backend in (("linux", "/usr/bin/bwrap"), ("darwin", "/usr/bin/sandbox-exec")):
        for environment in ({}, {"RUOCUN_SANDBOX": "0"}, {"DAO_SANDBOX": "0"}):
            launch = sandboxSpawn("ls", "/tmp/work", environ=environment, platform=platform, exists=lambda path: path == backend)
            assert launch["file"] == backend
        rejected = sandboxSpawn("ls", "/tmp/work", True, platform=platform, environ={"RUOCUN_SANDBOX": "1"})
        assert "不能整次绕过" in rejected["error"]
    assert "不支持" in sandboxSpawn("ls", "/tmp/work", environ={}, platform="freebsd")["error"]


def test_source_sandbox_platform_file_routes_and_missing_binaries():
    from ruocun.platform.sandbox import sandboxSpawn

    enabled = {"RUOCUN_SANDBOX": "1"}
    checked = []

    def exists(path):
        checked.append(path)
        return path in ("/usr/local/bin/bwrap", "/usr/bin/sandbox-exec")

    linux = sandboxSpawn("ls -l", "/tmp/work", environ=enabled, platform="linux", exists=exists)
    assert checked == ["/usr/bin/bwrap", "/bin/bwrap", "/usr/local/bin/bwrap"]
    assert linux["file"] == "/usr/local/bin/bwrap"
    mounts = [tuple(linux["args"][i + 1:i + 3]) for i, arg in enumerate(linux["args"])
              if arg in {"--ro-bind", "--ro-bind-try", "--bind"}]
    assert ("/", "/") not in mounts and ("/home", "/home") not in mounts
    assert ("/usr/bin", "/usr/bin") in mounts and ("/tmp/work", "/tmp/work") in mounts
    assert "--unshare-pid" in linux["args"] and "--unshare-net" in linux["args"]
    mac = sandboxSpawn("ls -l", '/tmp/a"b', environ=enabled, platform="darwin", exists=exists)
    assert mac["file"] == "/usr/bin/sandbox-exec" and mac["args"][-3:] == ["/bin/sh", "-c", "ls -l"]
    assert mac["args"][0] == "-p"
    profile = mac["args"][1]
    assert "(deny file-read*)" in profile and '(subpath "/usr/lib")' in profile
    assert '(allow file-read-data (literal "/"))' in profile and '(subpath "/")' not in profile
    assert '(literal "/private/var/select/sh")' in profile
    assert '(subpath "/tmp/a\\\"b")' in profile
    assert '(subpath "/private/var/folders")' not in profile and '(subpath "/private/tmp")' not in profile
    for platform, executable in (("linux", "bwrap"), ("darwin", "sandbox-exec")):
        result = sandboxSpawn("ls", "/tmp/work", environ=enabled, platform=platform, exists=lambda _: False)
        assert executable in result["error"]


def test_posix_shell_rejects_system_roots_as_project_directories():
    from ruocun.platform.sandbox import sandboxSpawn

    for platform in ("darwin", "linux"):
        for root in ("/", "//", "/tmp", "/mnt/c", "/workspace/../"):
            result = sandboxSpawn("pwd", root, environ={}, platform=platform, exists=lambda _: True)
            assert "error" in result


def test_mac_file_policy_allows_only_the_assigned_temporary_directory():
    from ruocun.platform.sandbox import sandboxSpawn

    assigned = "/private/tmp/ruocun-user/project-cache"
    result = sandboxSpawn("pwd", "/projects/example", platform="darwin", temporary=assigned, exists=lambda _: True)
    assert f'(subpath "{assigned}")' in result["args"][1]
    assert '(subpath "/private/tmp")' not in result["args"][1]


@pytest.mark.skipif(os.name != "nt", reason="Windows native fail-closed route")
def test_windows_bash_uses_only_the_selected_sandbox_mode(tmp_path):
    from ruocun.platform.shell_plan import buildShellPlan
    from ruocun.tools.exec_shell import execShellTool
    from ruocun.tools.managed_shell import ManagedShellManager
    from ruocun.tools.types import ToolContext, ToolRejected

    database = tmp_path / "fixture.db"
    database.write_text("existing test data", encoding="utf-8")
    command = "echo ok>shell-result.txt & type fixture.db"
    output = tmp_path / "shell-result.txt"
    backup = tmp_path / "fixture.db.ruocun-backup"
    environment = {**os.environ, "RUOCUN_MXC_EXEC": str(tmp_path / "missing-wxc-exec.exe")}
    selected_plan = buildShellPlan(command, str(tmp_path), environ=environment, analyze=False)

    class UnexpectedStore:
        async def prepare(self, *_):
            pytest.fail("unsupported sandbox prepared a durable runner")

    async def scenario():
        ctx = ToolContext(str(tmp_path), getShellPlan=lambda *_: selected_plan, sandboxEnabled=True)
        managed = ManagedShellManager(tmp_path / "session", "synthetic", UnexpectedStore())
        with pytest.raises(ToolRejected, match="MXC.*命令未执行"):
            await execShellTool.handler({"command": command}, ctx)
        ctx.managedShell = managed
        for background in (False, True):
            with pytest.raises(ToolRejected, match="MXC.*命令未执行"):
                await execShellTool.handler({"command": command, "background": background}, ctx)
            with pytest.raises(ToolRejected, match="MXC.*命令未执行"):
                await managed.execute(selected_plan, threading.Event(), background=background)
            with pytest.raises(ToolRejected, match="不能整次绕过"):
                await execShellTool.handler({"command": command, "background": background, "dangerouslyDisableSandbox": True}, ctx)
        assert not output.exists() and not backup.exists() and not (tmp_path / "session").exists()
        ctx.managedShell = None
        with pytest.raises(ToolRejected, match="不能整次绕过"):
            await execShellTool.handler({"command": command, "dangerouslyDisableSandbox": True}, ctx)
        ctx.getShellPlan = lambda *_: buildShellPlan(command, str(tmp_path), environ={**environment, "RUOCUN_SANDBOX": "0"},
                                                     analyze=False)
        with pytest.raises(ToolRejected, match="MXC.*命令未执行"):
            await execShellTool.handler({"command": command}, ctx)
        assert not output.exists() and not backup.exists()

        ctx.sandboxEnabled = False
        result = await execShellTool.handler({"command": command}, ctx)
        assert "[exit 0," in result and output.read_text().strip() == "ok"
        assert backup.read_bytes() == database.read_bytes()

    asyncio.run(scenario())
