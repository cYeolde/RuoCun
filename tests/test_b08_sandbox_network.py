"""Frozen sandbox.test.ts:27–49 network policy on the existing file sandbox."""


def test_shell_has_no_external_network_for_any_ambient_network_setting():
    from ruocun.platform.sandbox import sandboxSpawn

    command, cwd = "ls", "/tmp/work"
    for platform, switch in (("linux", "--unshare-net"), ("darwin", "(deny network*)")):
        for value in (None, "0", "1"):
            env = {} if value is None else {"RUOCUN_SANDBOX_NO_NET": value}
            spec = sandboxSpawn(command, cwd, environ=env, platform=platform, exists=lambda _: True)
            assert switch in " ".join(spec["args"])
            assert spec["args"][-3:] == ["/bin/sh", "-c", command]


def test_native_network_policy_cannot_replace_the_required_file_sandbox():
    from ruocun.platform.sandbox import sandboxNoNet, sandboxSpawn

    assert sandboxNoNet({})
    assert sandboxNoNet({"RUOCUN_SANDBOX_NO_NET": "", "DAO_SANDBOX_NO_NET": "1"})
    assert sandboxNoNet({"RUOCUN_SANDBOX_NO_NET": "true"})
    no_net = {"RUOCUN_SANDBOX_NO_NET": "1"}
    assert sandboxNoNet(no_net)
    assert "--unshare-net" in sandboxSpawn("ls", "/tmp/work", environ=no_net, platform="linux",
                                         exists=lambda _: True)["args"]
    assert "不能整次绕过" in sandboxSpawn("ls", "/tmp/work", True, environ=no_net, platform="linux")["error"]
    assert "找不到 bwrap" in sandboxSpawn("ls", "/tmp/work", environ=no_net, platform="linux",
                                          exists=lambda _: False)["error"]


def test_posix_shell_drops_unrelated_parent_values_and_uses_a_private_home():
    from ruocun.platform.sandbox import sandboxSpawn

    request = sandboxSpawn("python3 -V", "/tmp/work",
                           environ={"PATH": "/usr/bin:/bin", "ARBITRARY_PARENT_VALUE": "fixture"},
                           platform="linux", exists=lambda _: True)
    assert "--clearenv" in request["args"]
    assert "ARBITRARY_PARENT_VALUE" not in request["args"] and "fixture" not in request["args"]
    assert ["--setenv", "HOME", "/tmp"] in [request["args"][i:i + 3] for i in range(len(request["args"]))]


def test_linux_shell_refuses_an_elevated_process(monkeypatch):
    from ruocun.platform import sandbox

    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setattr(sandbox.os, "geteuid", lambda: 0, raising=False)
    spec = sandbox.sandboxSpawn("pwd", "/tmp/work", exists=lambda _: True)
    assert "root" in spec["error"]


def test_linux_process_drops_all_kernel_capabilities():
    from ruocun.platform.sandbox import linuxSandboxArgs

    args = linuxSandboxArgs("/workspace", "pwd", {}, [])
    assert ["--cap-drop", "ALL"] in [args[index:index + 2] for index in range(len(args))]
