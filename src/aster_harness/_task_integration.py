"""Merge host-captured worker content into the current task worktree."""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
import tempfile
from pathlib import Path

from ._task_worktree import git_mode

Entry = tuple[bytes, int]
Tree = dict[str, Entry]


def read_tree(archive: bytes) -> Tree:
    """Read a captured archive into path -> (content, executable mode)."""
    result: Tree = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        for member in stream:
            if member.isfile():
                content = stream.extractfile(member)
                assert content is not None
                result[member.name] = (content.read(), member.mode)
            elif member.issym():
                result[member.name] = (os.fsencode(member.linkname), 0o120000)
    return result


def merge(base: Tree, parent: Tree, worker: Tree) -> tuple[Tree, list[str], list[str]]:
    """Three-way merge a worker tree over the parent, returning changes, deletions and conflicts."""
    changes: Tree = {}
    deleted: list[str] = []
    conflicts: list[str] = []
    for path in sorted(base.keys() | worker.keys()):
        old, ours, theirs = base.get(path), parent.get(path), worker.get(path)
        if old == theirs or ours == theirs:
            continue
        # Link changes must never be silently dropped or applied as regular files.
        if any(value is not None and value[1] == 0o120000 for value in (old, ours, theirs)):
            conflicts.append(path)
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
            current: Entry | None = (target.read_bytes(), git_mode(target.stat().st_mode))
        else:
            current = None
        if current != parent.get(path):
            raise ValueError("workspace changed before integration: " + path)

    def stage(target: Path, content: bytes, mode: int) -> Path:
        fd, name = tempfile.mkstemp(prefix=".aster-integrate-", dir=target.parent)
        temporary = Path(name)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(content)
            os.chmod(temporary, mode)
            return temporary
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    staged: dict[str, Path] = {}
    backups: dict[str, Path] = {}
    applied: list[str] = []
    try:
        # Stage every replacement and rollback copy before touching any target.
        for path in paths:
            check(path)
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if path in parent:
                backups[path] = stage(target, *parent[path])
            if path in changes:
                staged[path] = stage(target, *changes[path])
        for path in paths:
            check(path)
            target = root / path
            if path in deleted:
                target.unlink()
            else:
                os.replace(staged[path], target)
            applied.append(path)
    except Exception as exc:
        unrestored: list[str] = []
        for path in reversed(applied):
            target = root / path
            try:
                # Never roll back over a subsequent external edit.
                if target.is_symlink():
                    raise ValueError("target became a symlink")
                current = (target.read_bytes(), git_mode(target.stat().st_mode)) if target.is_file() else None
                expected = changes.get(path)
                if current != expected or (target.exists() and not target.is_file()):
                    raise ValueError("target changed after integration")
                if path in backups:
                    os.replace(backups[path], target)
                else:
                    target.unlink()
            except Exception:
                unrestored.append(path)
        if unrestored:
            raise ValueError(
                f"integration failed; paths may be partially applied: {sorted(unrestored)}: {exc}"
            ) from exc
        raise
    finally:
        for temporary in (*staged.values(), *backups.values()):
            temporary.unlink(missing_ok=True)
