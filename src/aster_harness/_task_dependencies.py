"""Snapshot ignored runtime dependencies separately from deliverable code."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path

from ._task_worktree import _git


def _fingerprint(root: Path, limit: int, secret: bytes) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs.sort()
        files.sort()
        for name in [*dirs, *files]:
            item = Path(directory) / name
            relative = item.relative_to(root).as_posix()
            if secret in os.fsencode(relative):
                raise ValueError("runtime dependency path contains the model credential")
            info = item.lstat()
            digest.update(relative.encode() + b"\0" + str(info.st_mode).encode() + b"\0")
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(item)
                if secret in os.fsencode(target):
                    raise ValueError("runtime dependency link contains the model credential")
                if os.path.isabs(target) or not item.resolve(strict=False).is_relative_to(root):
                    raise ValueError("runtime dependency symlink escapes its directory")
                digest.update(os.fsencode(target) + b"\0")
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                if total > limit:
                    raise ValueError("runtime dependencies exceed workspace limit")
                tail = b""
                with item.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        if secret in tail + chunk:
                            raise ValueError("runtime dependencies contain the model credential")
                        tail = (tail + chunk)[-max(0, len(secret) - 1) :] if len(secret) > 1 else b""
                        digest.update(chunk)
                digest.update(b"\0")
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError("runtime dependencies contain an unsupported file")
    return digest.hexdigest(), total


def snapshot_dependencies(source: Path, destination: Path, paths: tuple[str, ...], limit: int, secret: str) -> None:
    destination.mkdir()
    try:
        _snapshot_dependencies(source, destination, paths, limit, secret)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def _snapshot_dependencies(source: Path, destination: Path, paths: tuple[str, ...], limit: int, secret: str) -> None:
    seen: list[Path] = []
    manifest: dict[str, dict[str, str | int]] = {}
    total_size = 0
    for raw in paths:
        if secret in raw:
            raise ValueError("runtime dependency path contains the model credential")
        relative = Path(raw)
        if not relative.parts or relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts:
            raise ValueError("runtime dependency paths must be repository-relative directories")
        if any(relative == other or relative in other.parents or other in relative.parents for other in seen):
            raise ValueError("runtime dependency paths must not overlap")
        seen.append(relative)
        original = source / relative
        if any(part.is_symlink() for part in [original, *list(original.parents)[: len(relative.parts) - 1]]):
            raise ValueError("runtime dependency path cannot be a symlink")
        if not original.is_dir() or not original.resolve().is_relative_to(source):
            raise ValueError("runtime dependency directory is unavailable")
        if _git(source, "ls-files", "--", str(relative)).strip():
            raise ValueError("runtime dependency directory contains tracked files")
        _git(source, "check-ignore", "-q", "--", str(relative))
        first, size = _fingerprint(original, limit - total_size, secret.encode())
        total_size += size
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(original, target, symlinks=True)
        second = _fingerprint(original, size, secret.encode())
        copied = _fingerprint(target, size, secret.encode())
        if (first, size) != second or (first, size) != copied:
            raise ValueError("runtime dependencies changed during capture")
        manifest[raw] = {"sha256": first, "bytes": size}
    (destination.parent / "runtime-dependencies.json").write_text(json.dumps(manifest, sort_keys=True))


def install_dependencies(snapshot: Path, workspace: Path, paths: tuple[str, ...]) -> None:
    for raw in paths:
        relative = Path(raw)
        target = workspace / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() or target.is_symlink():
            raise ValueError("runtime dependency path collides with tracked content")
        shutil.copytree(snapshot / relative, target, symlinks=True)
