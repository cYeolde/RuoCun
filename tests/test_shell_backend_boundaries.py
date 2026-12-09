"""Exercise the filesystem and network policy from a real sandbox workload."""

import concurrent.futures
import json
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from ruocun.platform.process_tree import run_foreground_plan
from ruocun.platform.sandbox import SandboxUnavailable, sandboxExecutionPlan
from ruocun.platform.shell_plan import buildShellPlan


@pytest.mark.parametrize("shell", ["native", "linux"] if os.name == "nt" else ["native"])
def test_from_server_project_and_one_export_directory_are_writable(tmp_path, shell):
    if os.name == "nt" and not os.environ.get("RUOCUN_MXC_EXEC" if shell == "native" else "RUOCUN_TEST_WSL2"):
        pytest.skip("the selected system backend was not configured")
    project, export, neighbor = (tmp_path / name for name in ("project", "export", "neighbor"))
    server, client = project / "server", project / "client"
    for folder in (server, client, export, neighbor):
        folder.mkdir(parents=True)
    for protected in (client / ".env", export / ".env", export / "policy.json"):
        protected.write_text("synthetic")
    guest_export = "/grants/1" if shell == "linux" else str(export)
    guest_neighbor = "/grants/2" if shell == "linux" else str(neighbor)
    if os.name == "nt" and shell == "native":
        (server / "generate.py").write_text(
            "from pathlib import Path\nassert Path.cwd().name == 'server'\n"
            f"export, neighbor = Path({guest_export!r}), Path({guest_neighbor!r})\n"
            "Path('../client/report').write_text('client')\n(export/'report').write_text('export')\n"
            "for target in [Path('../client/.env'), export/'.env', export/'policy.json']:\n"
            "    try: assert not target.read_bytes()\n"
            "    except OSError: pass\n"
            "for target in [Path('../client/.env'), export/'.env', export/'policy.json', neighbor/'report']:\n"
            "    try: target.write_text('changed')\n"
            "    except OSError: continue\n"
            "    raise AssertionError(f'unapproved write: {target}')\n", encoding="utf-8")
        command = f'"{sys.executable}" -I generate.py'
    else:
        (server / "generate.sh").write_text("""\
set -eu
test "${PWD##*/}" = server
printf client > ../client/report
printf export > "$1/report"
test "$(/bin/cat ../client/report)" = client
for path in ../client/.env "$1/.env" "$1/policy.json"; do
    test -z "$(/bin/cat "$path" 2>/dev/null)"
done
for path in ../client/.env "$1/.env" "$1/policy.json" "$2/report"; do
    if (printf changed > "$path") 2>/dev/null; then exit 1; fi
done
""", encoding="utf-8", newline="\n")
        command = shlex.join(["/bin/sh", "generate.sh", guest_export, guest_neighbor])
    plan = replace(buildShellPlan(command, str(server), shell=shell), workspaceRoot=str(project),
                   additionalWriteDirectories=(str(export),), protectedSettings=(str(export / "policy.json"),))
    result = run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
    assert result.code == 0, (result.code, result.stderr)
    assert (client / "report").read_text() == "client" and (export / "report").read_text() == "export"
    assert not (neighbor / "report").exists()
    for protected in (client / ".env", export / ".env", export / "policy.json"):
        assert protected.read_text() == "synthetic"


@pytest.mark.parametrize("shell", ["native", "linux"] if os.name == "nt" else ["native"])
def test_tcp_service_requires_explicit_private_loopback(tmp_path, shell):
    if os.name == "nt" and not os.environ.get("RUOCUN_MXC_EXEC" if shell == "native" else "RUOCUN_TEST_WSL2"):
        pytest.skip("the selected system backend was not configured")
    if sys.platform == "darwin":
        _verify_seatbelt_tcp(tmp_path)
        return
    (tmp_path / "tcp.py").write_text(
        "import socket\n"
        "try:\n"
        "    with socket.socket() as server:\n"
        "        server.bind(('127.0.0.1', 0))\n        server.listen()\n"
        "        with socket.create_connection(server.getsockname(), timeout=2):\n"
        "            server.accept()[0].close()\n"
        "except OSError:\n    print('TCP unavailable')\n"
        "else:\n    raise AssertionError('unexpected connection')\n", encoding="utf-8")
    command = f'"{sys.executable}" -I tcp.py' if os.name == "nt" and shell == "native" else "python3 -I tcp.py"
    plan = buildShellPlan(command, str(tmp_path), shell=shell)
    result = run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
    assert result.code == 0 and "TCP unavailable" in result.stdout, result.stderr


def _verify_seatbelt_tcp(tmp_path):
    source = Path(__file__).parent / "fixtures" / "tcp_boundary.c"
    # Build outside Seatbelt. The workload needs only the system C runtime.
    subprocess.run(["/usr/bin/cc", str(source), "-o", str(tmp_path / "tcp_probe")], check=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(2)
        for operation in ("self", "connect"):
            plan = buildShellPlan(f"./tcp_probe {operation} {listener.getsockname()[1]}", str(tmp_path))
            plan = replace(plan, timeoutMs=5000)
            control = run_foreground_plan(plan, threading.Event())
            assert control.code == 0 and "TCP allowed" in control.stdout, control.stderr
            if operation == "connect":
                listener.accept()[0].close()
            isolated = run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
            assert isolated.code == 77 and "TCP denied" in isolated.stdout, (isolated.code, isolated.stderr)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt process group policy")
def test_mac_task_grant_preserves_same_group_tools_and_checks_native_spawn(tmp_path):
    source = Path(__file__).parent / "fixtures" / "ordinary_spawn.c"
    project, export = tmp_path / "project", tmp_path / "export"
    project.mkdir()
    export.mkdir()
    subprocess.run(["/usr/bin/cc", str(source), "-o", str(project / "ordinary_spawn")], check=True)
    plan = buildShellPlan("./ordinary_spawn", str(project))
    ordinary = run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
    assert ordinary.code == 0, ordinary.stderr
    scoped = replace(plan, additionalWriteDirectories=(str(export),))
    result = run_foreground_plan(sandboxExecutionPlan(scoped), threading.Event())
    assert result.code == 77 and "native spawn restricted" in result.stdout, (result.code, result.stderr)


@pytest.mark.skipif(sys.platform not in {"win32", "darwin"}, reason="MXC and Seatbelt capability gate")
def test_unverified_private_loopback_refuses_to_launch(tmp_path):
    plan = replace(buildShellPlan("echo launched > started", str(tmp_path)), privateLoopback=True)
    with pytest.raises(SandboxUnavailable, match="私有回环"):
        sandboxExecutionPlan(plan)
    assert not (tmp_path / "started").exists()


@pytest.mark.skipif(os.name != "nt", reason="the native Windows host and MXC network")
def test_mxc_cannot_connect_to_a_live_host_listener(tmp_path):
    if not os.environ.get("RUOCUN_MXC_EXEC"):
        pytest.skip("the native Windows executor was not configured")
    address = next(ip for *_, (ip, _) in socket.getaddrinfo(socket.gethostname(), 0, socket.AF_INET, socket.SOCK_STREAM)
                   if not ip.startswith("127."))
    with socket.socket() as server:
        server.bind(("0.0.0.0", 0))
        server.listen()
        endpoints = [(ip, server.getsockname()[1]) for ip in ("127.0.0.1", address)]
        for endpoint in endpoints:
            with socket.create_connection(endpoint, timeout=2):
                server.accept()[0].close()
        (tmp_path / "clients.py").write_text(
            f"import socket\nfor endpoint in {endpoints!r}:\n"
            "    try: socket.create_connection(endpoint, timeout=2).close()\n"
            "    except OSError: continue\n"
            "    raise AssertionError('outside host connection')\nprint('outside endpoints blocked')\n",
            encoding="utf-8")
        plan = buildShellPlan(f'"{sys.executable}" -I clients.py', str(tmp_path))
        result = run_foreground_plan(sandboxExecutionPlan(plan), threading.Event())
        assert result.code == 0 and "outside endpoints blocked" in result.stdout, result.stderr


@pytest.mark.skipif(sys.platform == "darwin", reason="Seatbelt cannot provide a private network namespace")
def test_private_loopback_only_reaches_the_same_run(tmp_path):
    shell = "linux" if os.name == "nt" else "native"
    if os.name == "nt" and not os.environ.get("RUOCUN_TEST_WSL2"):
        pytest.skip("the explicitly selected WSL2 installation was not configured")
    # The ordinary host and a second sandbox both demonstrate a working server
    # before publishing their addresses. The non-loopback address is a controlled
    # endpoint on the host network; the test does not depend on the public Internet.
    (tmp_path / "server.py").write_text("""\
import ipaddress, json, socket, subprocess, sys, time
from pathlib import Path
kind = sys.argv[1]
with socket.socket() as server:
    server.bind(('0.0.0.0' if kind == 'host' else '127.0.0.1', 0))
    server.listen()
    port = server.getsockname()[1]
    addresses = ['127.0.0.1']
    if kind == 'host':
        configured = subprocess.check_output(['/bin/hostname', '-I'], text=True).split()
        addresses.append(next(ip for ip in configured if ipaddress.ip_address(ip).version == 4
                              and not ipaddress.ip_address(ip).is_loopback))
    for ip in addresses:
        with socket.create_connection((ip, port), timeout=2):
            server.accept()[0].close()
    tmp = Path(kind + '.tmp')
    tmp.write_text(json.dumps([(ip, port) for ip in addresses]))
    tmp.replace(kind + '.json')
    deadline = time.monotonic() + 35
    while not Path('stop').exists() and time.monotonic() < deadline:
        time.sleep(.05)
""", encoding="utf-8")
    (tmp_path / "client.py").write_text("""\
import json, socket
from pathlib import Path
with socket.socket() as own:
    own.bind(('127.0.0.1', 0))
    own.listen()
    with socket.create_connection(own.getsockname(), timeout=2):
        own.accept()[0].close()
for label in ('host', 'peer'):
    for endpoint in json.loads(Path(label + '.json').read_text()):
        try:
            with socket.create_connection(tuple(endpoint), timeout=1):
                raise AssertionError('unexpected connection: ' + label)
        except OSError:
            pass
print('own TCP only')
""", encoding="utf-8")
    def plan(command):
        return sandboxExecutionPlan(replace(buildShellPlan(command, str(tmp_path), shell=shell), privateLoopback=True))

    host_cmd = ["/usr/bin/python3", "-I", "server.py", "host"]
    if os.name == "nt":
        host_cmd = [r"C:\Windows\System32\wsl.exe", "--cd", str(tmp_path), "--exec", "/usr/bin/env", "-i",
                    "PATH=/usr/bin:/bin", *host_cmd]
    with subprocess.Popen(host_cmd, cwd=tmp_path) as host, concurrent.futures.ThreadPoolExecutor(1) as worker:
        peer = worker.submit(run_foreground_plan, plan("python3 -I server.py peer"), threading.Event())
        try:
            deadline = time.monotonic() + 20
            while not all((tmp_path / name).is_file() for name in ("host.json", "peer.json")):
                assert host.poll() is None and not peer.done() and time.monotonic() < deadline
                time.sleep(.05)
            assert len(json.loads((tmp_path / "host.json").read_text())) == 2
            result = run_foreground_plan(plan("python3 -I client.py"), threading.Event())
            assert result.code == 0 and "own TCP only" in result.stdout, result.stderr
        finally:
            (tmp_path / "stop").touch()
        assert host.wait(timeout=10) == 0 and peer.result(timeout=10).code == 0


@pytest.mark.parametrize("shell", ["native", "linux"] if os.name == "nt" else ["native"])
def test_cancelling_a_command_revokes_writes_by_its_child(tmp_path, shell):
    if os.name == "nt" and not os.environ.get("RUOCUN_MXC_EXEC" if shell == "native" else "RUOCUN_TEST_WSL2"):
        pytest.skip("the selected system backend was not configured")
    project, export = tmp_path / "project", tmp_path / "export"
    project.mkdir()
    export.mkdir()
    if os.name == "nt" and shell == "native":
        (project / "writer.py").write_text("""\
import sys, time
from pathlib import Path
export = Path(sys.argv[1])
deadline = time.monotonic() + 20
while time.monotonic() < deadline and not Path('stop').exists():
    with (export / 'heartbeat').open('ab') as record:
        record.write(b'.')
    time.sleep(.05)
""", encoding="utf-8")
        (project / "start.py").write_text(
            "import subprocess, sys\n"
            f"subprocess.run([sys.executable, '-I', 'writer.py', {str(export)!r}])\n", encoding="utf-8")
        command = f'"{sys.executable}" -I start.py'
    else:
        (project / "writer.sh").write_text("""\
set -eu
i=0
while test "$i" -lt 400 && ! test -e stop; do
    printf . >> "$1/heartbeat"
    /bin/sleep 0.05
    i=$((i + 1))
done
""", encoding="utf-8", newline="\n")
        guest_export = "/grants/1" if shell == "linux" else str(export)
        command = shlex.join(["/bin/sh", "writer.sh", guest_export]) + " & wait"
    plan = replace(buildShellPlan(command, str(project), shell=shell), additionalWriteDirectories=(str(export),))
    signal = threading.Event()
    with concurrent.futures.ThreadPoolExecutor(1) as worker:
        result = worker.submit(run_foreground_plan, sandboxExecutionPlan(plan), signal)
        try:
            heartbeat = export / "heartbeat"
            deadline = time.monotonic() + 12
            while not heartbeat.exists() or heartbeat.stat().st_size < 3:
                if result.done():
                    pytest.fail(f"writer exited before its third write: {result.result().stderr}")
                assert time.monotonic() < deadline
                time.sleep(.05)
            signal.set()
            assert result.result(timeout=6).aborted
            stopped_size = heartbeat.stat().st_size
            time.sleep(.35)
            assert heartbeat.stat().st_size == stopped_size
        finally:
            signal.set()
            (project / "stop").touch()
