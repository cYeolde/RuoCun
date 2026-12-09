"""Bounded, local Git/worktree snapshots; never execute project hooks or historical commands."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from ..memory.secrets import findSecrets
from ..memory.store import MemoryStore
from ..permissions.engine import credentialFile
from ..session.archive import digest

MAX_BYTES = 32 * 1024 * 1024
MAX_FILE = 1024 * 1024
MAX_FILES = 4096
_SOURCE_SUFFIXES = {".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".rs", ".go", ".java", ".c", ".h", ".cpp", ".cs"}


def _credential_path(value: str) -> bool:
    path = PurePosixPath(value)
    if {part.casefold() for part in path.parts} & {".ssh", ".aws", ".azure", ".gnupg"}:
        return True
    if not credentialFile(value):
        return False
    # The execution approval predicate intentionally also flags credentials.py.
    # A source module is allowed here, subject to content scanning; actual login
    # directories and non-source credential/config files remain excluded.
    return not (path.stem.casefold() == "credentials" and path.suffix.casefold() in _SOURCE_SUFFIXES
                and not credentialFile(str(path.parent)))


def relative(value: str) -> str:
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or path.as_posix() != value or "\\" in value or ":" in value
            or any(ord(c) < 32 or c in '<>"|?*' for c in value)
            or any(p in {"", ".", "..", ".git", ".ruocun"} or PureWindowsPath(p).is_reserved()
                   or p.endswith((".", " ")) for p in value.split("/"))
            or _credential_path(value)):
        raise ValueError("回放文件路径越界、含凭据或属于控制目录。")
    return value


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}",
                             "-C", str(repo), *args], input=data, capture_output=True, env=env, timeout=30)
    if result.returncode:
        raise ValueError("无法读取本地 Git 版本；未执行项目命令。")
    return result.stdout


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_json(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("来源必须是大小受限的普通 JSON 文件。")
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise ValueError("来源超过大小上限。")
    value = json.loads(raw, parse_constant=lambda _x: (_ for _ in ()).throw(ValueError("Invalid JSON number")))
    if not isinstance(value, dict):
        raise ValueError("回放材料必须是 JSON 对象。")
    return value


def publish(path: Path, value: dict[str, Any]) -> None:
    publish_bytes(path, json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2,
                                  allow_nan=False).encode("utf-8"))


def publish_bytes(path: Path, data: bytes) -> None:
    """Standalone operator artifacts; this does not open or emulate a product session.

    Windows uses the existing native private publisher. POSIX installs a private,
    fsynced temporary file with an exclusive link, never replacing old evidence.
    """
    if len(data) > MAX_BYTES:
        raise ValueError("回放材料超过大小上限。")
    if path.exists() or path.is_symlink():
        raise ValueError("回放材料已存在，先核实原文件，不覆盖旧证据。")
    if os.name == "nt":
        MemoryStore._publishBytes(path, data)
        return
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.absolute() != path.parent.resolve():
        raise ValueError("回放材料目录不能通过符号链接重定向。")
    descriptor, temporary = tempfile.mkstemp(prefix=".replay-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def tree_files(repo: Path, commit: str) -> dict[str, dict[str, Any]]:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("初始版本必须是完整 Git commit。")
    entries: dict[str, dict[str, Any]] = {}
    for row in git(repo, "ls-tree", "-rlz", commit).split(b"\0"):
        if not row:
            continue
        metadata, raw_name = row.split(b"\t", 1)
        mode, kind, oid, size = metadata.decode("ascii").split()
        name = relative(raw_name.decode("utf-8"))
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise ValueError("初始树含链接／子模块，需独立准备夹具。")
        entries[name] = {"oid": oid, "size": int(size), "executable": mode == "100755"}
    if len(entries) > MAX_FILES or any(e["size"] > MAX_FILE for e in entries.values()) or sum(
            e["size"] for e in entries.values()) > MAX_BYTES:
        raise ValueError("初始树超过自动采集预算，需缩小为独立任务夹具。")
    request = "".join(e["oid"] + "\n" for e in entries.values()).encode()
    response = git(repo, "cat-file", "--batch", data=request) if entries else b""
    offset = 0
    for entry in entries.values():
        end = response.index(b"\n", offset)
        oid, kind, size = response[offset:end].decode("ascii").split()
        length = int(size)
        if oid != entry["oid"] or kind != "blob" or length != entry["size"]:
            raise ValueError("Git 对象读取不一致。")
        raw = response[end + 1:end + 1 + length]
        if len(raw) != length or response[end + 1 + length:end + 2 + length] != b"\n":
            raise ValueError("Git 对象内容不完整。")
        if findSecrets(raw.decode("utf-8", "replace")):
            raise ValueError("初始版本含疑似凭据，不自动打包。")
        entry["sha256"] = sha(raw)
        offset = end + 2 + length
    if offset != len(response):
        raise ValueError("Git 对象存在额外内容。")
    return entries


def _worktree_file(root: Path, name: str) -> tuple[bytes, bool] | None:
    path = root / relative(name)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (path.resolve() != path.absolute() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size > MAX_FILE):
        raise ValueError("初始文件不是可冻结的常规文件。")
    with path.open("rb") as stream:
        raw = stream.read(MAX_FILE + 1)
        after = os.fstat(stream.fileno())
    if (len(raw) > MAX_FILE or (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        raise ValueError("采集时文件发生变化。")
    if findSecrets(raw.decode("utf-8", "replace")):
        raise ValueError("初始文件含疑似凭据，未打包。")
    return raw, bool(info.st_mode & stat.S_IXUSR) if os.name != "nt" else False


def capture_baseline(cwd: Path, output: Path) -> dict[str, Any]:
    cwd = cwd.resolve(strict=True)
    root = Path(git(cwd, "rev-parse", "--show-toplevel").decode().strip()).resolve(strict=True)
    if output.resolve().is_relative_to(root):
        raise ValueError("初始材料必须存放在任务工作区外。")
    commit = git(root, "rev-parse", "HEAD").decode().strip()
    base = tree_files(root, commit)
    others = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    names = sorted(set(base) | {relative(n.decode()) for n in others.split(b"\0") if n})
    if len(names) > MAX_FILES:
        raise ValueError("初始文件过多。")
    captured = {name: _worktree_file(root, name) for name in names}
    if sum(len(item[0]) for item in captured.values() if item is not None) > MAX_BYTES:
        raise ValueError("初始工作树超过采集预算。")
    if (git(root, "rev-parse", "HEAD").decode().strip() != commit
            or git(root, "ls-files", "--others", "--exclude-standard", "-z") != others
            or any(_worktree_file(root, name) != item for name, item in captured.items())):
        raise ValueError("初始工作树不稳定，未声明快照成功。")
    inputs = []
    deletions = []
    files = {}
    for name, item in captured.items():
        if item is None:
            deletions.append(name)
            continue
        raw, executable = item
        fingerprint = sha(raw)
        files[name] = {"sha256": fingerprint, "executable": executable}
        if (name not in base or fingerprint != base[name]["sha256"]
                or os.name != "nt" and executable != base[name]["executable"]):
            file = output / "inputs" / fingerprint
            if not file.exists():
                publish_bytes(file, raw)
            elif sha(file.read_bytes()) != fingerprint:
                raise ValueError("同名初始输入摘要不符。")
            inputs.append({"path": name, "file": str(file.resolve()), "sha256": fingerprint,
                           "executable": executable})
    value = {"schema": "ruocun-replay-baseline-v1", "repository": str(root), "commit": commit,
             "tree": git(root, "rev-parse", commit + "^{tree}").decode().strip(),
             "execution_directory": cwd.relative_to(root).as_posix(), "files": files,
             "inputs": inputs, "initial_deletions": deletions,
             "limitations": ["Ignored files are not captured; missing dependencies require explicit fixtures.",
                             "Stable reads are not a filesystem-wide transaction."]}
    value["id"] = digest(value)
    publish(output / "baseline.json", value)
    return value


def validate_baseline(path: Path) -> dict[str, Any]:
    value = read_json(path)
    if value.get("schema") != "ruocun-replay-baseline-v1" or value.get("id") != digest({
            k: v for k, v in value.items() if k != "id"}):
        raise ValueError("初始状态清单摘要不符。")
    repo = Path(value["repository"]).resolve(strict=True)
    base = tree_files(repo, value["commit"])
    if git(repo, "rev-parse", value["commit"] + "^{tree}").decode().strip() != value["tree"]:
        raise ValueError("初始提交树不符。")
    expected = {name: {"sha256": e["sha256"], "executable": e["executable"]} for name, e in base.items()}
    for name in value["initial_deletions"]:
        del expected[relative(name)]
    for item in value["inputs"]:
        file = Path(item["file"])
        if file.resolve().is_relative_to(repo) or file.is_symlink() or file.stat().st_size > MAX_FILE:
            raise ValueError("初始输入必须是工作区外的冻结文件。")
        if sha(file.read_bytes()) != item["sha256"]:
            raise ValueError("初始输入已被修改。")
        expected[relative(item["path"])] = {"sha256": item["sha256"], "executable": item["executable"]}
    # On Windows, the executable bit is not observable from the working tree.
    if os.name == "nt":
        expected = {name: {**entry, "executable": False} for name, entry in expected.items()}
    if expected != value["files"]:
        raise ValueError("初始文件清单无法从提交和输入完整还原。")
    directory = value["execution_directory"]
    if directory != ".":
        relative(directory)
    return value
