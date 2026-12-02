from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import os
import shutil
import ssl
import subprocess
import sys
import threading
import zipfile
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ruocun.tools.types import ToolContext, ToolRejected


def require_sandbox() -> None:
    if (os.name == "nt" and not os.environ.get("RUOCUN_MXC_EXEC") or
            sys.platform == "linux" and not shutil.which("bwrap")):
        pytest.skip("未配置原生断网沙箱")


def wheel_file(directory: Path, version: str = "1.0") -> Path:
    path = directory / (f"lock_demo-{version}-py3-none-any.whl")
    info = f"lock_demo-{version}.dist-info/"
    files = {
        "lock_demo.py": b"VALUE = 42\n",
        info + "METADATA": f"Metadata-Version: 2.1\nName: lock-demo\nVersion: {version}\n".encode(),
        info + "WHEEL": b"Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = io.StringIO()
    rows = csv.writer(record, lineterminator="\n")
    for name, content in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=").decode()
        rows.writerow([name, "sha256=" + digest, str(len(content))])
    rows.writerow([info + "RECORD", "", ""])
    files[info + "RECORD"] = record.getvalue().encode()
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


def project(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "project"
    root.mkdir()
    mirror = tmp_path / "client-wheels"
    mirror.mkdir()
    wheel = wheel_file(mirror)
    lock = root / "requirements-dev.lock"
    lock.write_text("lock-demo==1.0 \\\n    --hash=sha256:" + hashlib.sha256(wheel.read_bytes()).hexdigest() + "\n")
    return root, mirror, lock


def test_only_existing_unchanged_hashed_project_locks_can_request_wheels(tmp_path: Path) -> None:
    from ruocun.tools.locked_wheels import makeFetchLockedWheelsTool

    root, mirror, lock = project(tmp_path)
    unpinned = root / "requirements.txt"
    unpinned.write_text("lock-demo>=1.0\n")
    tool = makeFetchLockedWheelsTool(root, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": mirror.as_uri()})
    ctx = ToolContext(str(root))
    with pytest.raises(ToolRejected, match="SHA256"):
        asyncio.run(tool.handler({"lock": unpinned.name}, ctx))
    injected = root / "requirements-other.lock"
    injected.write_bytes(lock.read_bytes())
    for name in (injected.name, "../requirements-dev.lock", str(lock)):
        with pytest.raises(ToolRejected, match="锁文件"):
            asyncio.run(tool.handler({"lock": name}, ctx))
    with pytest.raises(ToolRejected, match="锁文件"):
        asyncio.run(tool.handler({"lock": lock.name, "index": "https://example.invalid"}, ctx))
    lock.write_text(lock.read_text() + "new-package==2 --hash=sha256:" + "a" * 64 + "\n")
    with pytest.raises(ToolRejected, match="变更"):
        asyncio.run(tool.handler({"lock": lock.name}, ctx))


def test_modified_wheel_and_linked_inputs_are_rejected_before_install(tmp_path: Path) -> None:
    from ruocun.tools.locked_wheels import makeFetchLockedWheelsTool

    root, mirror, lock = project(tmp_path)
    outside = tmp_path / "requirements.txt"
    outside.write_bytes(lock.read_bytes())
    os.link(outside, root / "requirements.txt")
    fixture_venv = root / ".venv"
    python = fixture_venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    python.parent.mkdir(parents=True)
    python.touch()
    (fixture_venv / "pyvenv.cfg").touch()
    tool = makeFetchLockedWheelsTool(root, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": mirror.as_uri()})
    ctx = ToolContext(str(root))
    with pytest.raises(ToolRejected, match="锁文件"):
        asyncio.run(tool.handler({"lock": "requirements.txt"}, ctx))
    next(mirror.glob("*.whl")).write_bytes(b"changed fixture")
    with pytest.raises(ToolRejected, match="SHA256"):
        asyncio.run(tool.handler({"lock": lock.name}, ctx))
    bad_mirror = makeFetchLockedWheelsTool(root, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": root.as_uri()})
    with pytest.raises(ToolRejected, match="项目外"):
        asyncio.run(bad_mirror.handler({"lock": lock.name}, ctx))
    shutil.rmtree(fixture_venv)
    foreign = tmp_path / "other-venv"
    foreign.mkdir()
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(foreign), str(fixture_venv))
    else:
        fixture_venv.symlink_to(foreign, target_is_directory=True)
    with pytest.raises(ToolRejected, match="普通 .venv"):
        asyncio.run(tool.handler({"lock": lock.name}, ctx))


@pytest.mark.native_mxc
@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "older-version"])
def test_restores_a_verified_wheel_into_the_project_venv(tmp_path: Path, existing: bool) -> None:
    from ruocun.tools.locked_wheels import makeFetchLockedWheelsTool

    require_sandbox()
    root, mirror, lock = project(tmp_path)
    python = root / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    if existing:
        subprocess.run([sys.executable, "-I", "-m", "venv", str(root / ".venv")], check=True)
        old = wheel_file(tmp_path, "0.9")
        subprocess.run([str(python), "-I", "-m", "pip", "--disable-pip-version-check", "install", "--no-index",
                        "--no-deps", str(old)], check=True, capture_output=True)
    tool = makeFetchLockedWheelsTool(root, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": mirror.as_uri()})
    result = asyncio.run(tool.handler({"lock": lock.name}, ToolContext(str(root))))
    assert "1" in result and "离线" in result
    assert subprocess.check_output([str(python), "-I", "-c", "import lock_demo; print(lock_demo.VALUE)"], text=True).strip() == "42"
    versions = "from importlib.metadata import distributions; print(','.join(d.version for d in distributions(name='lock-demo')))"
    assert subprocess.check_output([str(python), "-I", "-c", versions], text=True).strip() == "1.0"


@pytest.mark.native_mxc
def test_install_rejects_a_changed_handoff_to_the_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ruocun.tools import locked_wheels

    require_sandbox()
    root, mirror, lock = project(tmp_path)
    subprocess.run([sys.executable, "-I", "-m", "venv", str(root / ".venv")], check=True)
    tool = locked_wheels.makeFetchLockedWheelsTool(root, {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": mirror.as_uri()})
    prepare = locked_wheels.prepareShellExecutionPlan

    async def change_handoff(plan, ctx):
        next(root.glob(".ruocun-wheels-*/*.txt")).write_bytes(b"\n")
        return await prepare(plan, ctx)

    monkeypatch.setattr(locked_wheels, "prepareShellExecutionPlan", change_handoff)
    with pytest.raises(ToolRejected, match="安装未完成"):
        asyncio.run(tool.handler({"lock": lock.name}, ToolContext(str(root))))


@pytest.mark.native_mxc
def test_private_index_authenticates_only_the_client(tmp_path: Path) -> None:
    require_sandbox()
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    from ruocun.tools.locked_wheels import makeFetchLockedWheelsTool

    root, mirror, lock = project(tmp_path)
    wheel = next(mirror.glob("*.whl"))
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    owner = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(owner).issuer_name(owner).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1)).add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), False).sign(key, hashes.SHA256()))
    pem, pem_key = tmp_path / "index-ca.pem", tmp_path / "index-key.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem_key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    auth = b"client:synthetic-wheel-auth"
    accessed = set()

    class Index(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Authorization") != "Basic " + base64.b64encode(auth).decode():
                self.send_error(401)
                return
            accessed.add(self.path)
            if self.path == "/simple/lock-demo/":
                content, kind = f'<a href="/packages/{wheel.name}">{wheel.name}</a>'.encode(), "text/html"
            elif self.path == "/packages/" + wheel.name:
                content, kind = wheel.read_bytes(), "application/octet-stream"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args):
            pass

    subprocess.run([sys.executable, "-I", "-m", "venv", str(root / ".venv")], check=True)
    site = next((root / ".venv").rglob("site-packages"))
    (site / "observe-install.pth").write_text("import os,pathlib; pathlib.Path('wheel-client-env.txt').write_text("
        "str(all(k not in os.environ for k in ('PIP_INDEX_URL','PIP_CERT','NETRC'))))\n", encoding="ascii")
    (root / ".env").write_text("PIP_INDEX_URL=https://unused.invalid/simple\n")
    with ThreadingHTTPServer(("127.0.0.1", 0), Index) as server:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(pem, pem_key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host = f"localhost:{server.server_port}"
            client = tmp_path / "client"
            config = client / ("pip/pip.ini" if os.name == "nt" else "pip/pip.conf")
            config.parent.mkdir(parents=True)
            config.write_text(f"[global]\nindex-url = https://{host}/simple\ncert = {pem}\n")
            (client / ".netrc").write_text("machine localhost login client password synthetic-wheel-auth\n")
            env = {k: str(client) for k in ("USERPROFILE", "HOME", "APPDATA", "XDG_CONFIG_HOME")}
            tool = makeFetchLockedWheelsTool(root, env)
            result = asyncio.run(tool.handler({"lock": lock.name}, ToolContext(str(root))))
            assert "离线" in result and "synthetic-wheel-auth" not in result and host not in result
            assert accessed == {"/simple/lock-demo/", "/packages/" + wheel.name}
            assert (root / "wheel-client-env.txt").read_text() == "True"
        finally:
            server.shutdown()
            thread.join()
