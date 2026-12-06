"""Resolve a shared repository identity without running repository-supplied commands."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path


def checkoutRoot(cwd: Path) -> Path:
    root = cwd.resolve()
    return next((parent for parent in (root, *root.parents) if (parent / ".git").exists()), root)


def projectRoot(cwd: Path) -> Path:
    root = cwd.resolve()
    for parent in (root, *root.parents):
        git = parent / ".git"
        if git.is_dir():
            return parent
        if git.is_file():
            try:
                line = git.read_text(encoding="utf-8").strip()
                if not line.startswith("gitdir: "):
                    continue
                private = (parent / line[8:]).resolve()
                common_file = private / "commondir"
                if common_file.is_file():
                    common = (private / common_file.read_text(encoding="utf-8").strip()).resolve()
                    if common.name == ".git" and common.is_dir():
                        return common.parent
                return parent
            except (OSError, UnicodeError):
                continue
    return root


def projectId(cwd: Path) -> str:
    root = projectRoot(cwd)
    marker = root / ".ruocun" / "project-id"
    try:
        value = marker.read_text(encoding="ascii").strip()
        if marker.is_symlink() or not re.fullmatch(r"repo-[0-9a-f]{32}", value):
            raise ValueError("Invalid project identity; preserve marker for inspection")
        return value
    except FileNotFoundError:
        # Persist this same value on first mutation; moving a repository thereafter
        # retains its identity, while independent same-named repositories differ.
        return "repo-" + hashlib.sha256(os.path.normcase(str(root)).encode()).hexdigest()[:32]


def agentDirectory(cwd: Path, userRoot: Path, name: str, scope: str) -> Path:
    if scope == "local":
        checkout = hashlib.sha256(os.path.normcase(str(checkoutRoot(cwd))).encode()).hexdigest()[:16]
        return userRoot / "agent-local" / projectId(cwd) / checkout / name
    return (userRoot if scope == "user" else projectRoot(cwd) / ".ruocun") / "agents" / "memory" / name

