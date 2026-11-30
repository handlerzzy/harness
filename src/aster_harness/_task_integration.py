"""Merge host-captured worker content into the current task worktree."""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

File = tuple[bytes, int]
Tree = dict[str, File]


def unpack(archive: bytes) -> Tree:
    result: Tree = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        for member in stream:
            if member.isfile():
                content = stream.extractfile(member)
                assert content is not None
                result[member.name] = (content.read(), member.mode)
    return result


def merge(base: Tree, parent: Tree, worker: Tree) -> tuple[Tree, list[str], list[str]]:
    changes: Tree = {}
    deleted: list[str] = []
    conflicts: list[str] = []
    for path in sorted(base.keys() | worker.keys()):
        old, ours, theirs = base.get(path), parent.get(path), worker.get(path)
        if old == theirs or ours == theirs:
            continue
        if ours == old:
            merged = theirs
        elif old is None or ours is None or theirs is None or ours[1] != old[1] or theirs[1] != old[1]:
            conflicts.append(path)
            continue
        else:
            with tempfile.TemporaryDirectory(prefix="aster-merge-") as temp:
                files = [Path(temp) / name for name in ("parent", "base", "worker")]
                for item, value in zip(files, (ours, old, theirs), strict=True):
                    item.write_bytes(value[0])
                process = subprocess.run(
                    ["git", "merge-file", "-p", *(str(item) for item in files)], capture_output=True, timeout=60
                )
                if process.returncode != 0:
                    conflicts.append(path)
                    continue
                merged = (process.stdout, ours[1])
        if merged is None:
            deleted.append(path)
        else:
            changes[path] = merged
    return changes, deleted, conflicts


def apply(root: Path, parent: Tree, changes: Tree, deleted: list[str]) -> None:
    """Check all affected files again before installing prepared changes."""
    paths = sorted(set(changes) | set(deleted))

    def check(path: str) -> None:
        target = root / path
        for directory in list(target.parents)[: len(Path(path).parts) - 1]:
            if directory.exists() and not directory.is_dir():
                raise ValueError("integration parent is not a directory: " + path)
        if any(part.is_symlink() for part in (target, *list(target.parents)[: len(Path(path).parts) - 1])):
            raise ValueError("workspace changed before integration: " + path)
        if target.exists():
            if not target.is_file() or target.stat().st_nlink != 1:
                raise ValueError("unsupported integration target: " + path)
            current: File | None = (target.read_bytes(), 0o755 if target.stat().st_mode & 0o111 else 0o644)
        else:
            current = None
        if current != parent.get(path):
            raise ValueError("workspace changed before integration: " + path)

    for path in paths:
        check(path)
    for path in paths:
        check(path)
        target = root / path
        if path in deleted:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            content, mode = changes[path]
            fd, temporary = tempfile.mkstemp(prefix=".aster-integrate-", dir=target.parent)
            try:
                with os.fdopen(fd, "wb") as output:
                    output.write(content)
                os.chmod(temporary, mode)
                check(path)
                os.replace(temporary, target)
            finally:
                Path(temporary).unlink(missing_ok=True)
