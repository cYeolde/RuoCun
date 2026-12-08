"""Bounded, versioned skill bundles. Resource contents stay out of model context."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
from typing import Any

MAX_FILES = 32
MAX_FILE_BYTES = 256 * 1024
MAX_BUNDLE_BYTES = 1024 * 1024


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def safeResource(name: str) -> bool:
    path = PurePosixPath(name)
    return (not path.is_absolute() and "\\" not in name and ":" not in name
            and all(part not in {"", ".", ".."} for part in name.split("/"))
            and len(path.parts) >= 2 and path.parts[0] in {"references", "scripts", "assets"})


def bundleSnapshot(file: Path) -> dict[str, str]:
    root = file.parent.resolve(strict=True)
    if file.is_symlink() or file.resolve(strict=True).parent != root:
        raise ValueError("Skill entrypoint must be a regular bundle file")
    paths = {"SKILL.md": file}
    for folder in ("references", "scripts", "assets"):
        directory = root / folder
        if directory.is_symlink():
            raise ValueError("Skill resources cannot be symlinks")
        if directory.exists():
            for path in directory.rglob("*"):
                if path.is_symlink():
                    raise ValueError("Skill resources cannot be symlinks")
                if path.is_file():
                    relative = path.relative_to(root).as_posix()
                    if not safeResource(relative):
                        raise ValueError("Invalid skill resource")
                    paths[relative] = path
    if len(paths) > MAX_FILES:
        raise ValueError("Skill bundle exceeds file budget")
    total = 0
    hashes = {}
    for name, path in sorted(paths.items()):
        if not path.resolve(strict=True).is_relative_to(root):
            raise ValueError("Resource escaped skill directory")
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        total += len(raw)
        if len(raw) > MAX_FILE_BYTES or total > MAX_BUNDLE_BYTES:
            raise ValueError("Skill bundle exceeds byte budget")
        hashes[name] = hashlib.sha256(raw).hexdigest()
    return hashes


def skillVersion(body: str, resources: dict[str, str] | None = None) -> str:
    return digest({"hashes": resources}) if resources else hashlib.sha256(body.encode()).hexdigest()
