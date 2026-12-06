"""Capture real Git working content without touching the source index or refs.

Worktrees are linked to a private host repository, never the user's Git metadata.
Unsupported file kinds and repository layouts fail before model execution.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path

from ._task_archive import extract_task_archive


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_AUTHOR_NAME": "Worker baseline",
        "GIT_AUTHOR_EMAIL": "worker@invalid",
        "GIT_COMMITTER_NAME": "Worker baseline",
        "GIT_COMMITTER_EMAIL": "worker@invalid",
    }
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args],
            input=data,
            capture_output=True,
            timeout=60,
            env=environment,
            check=True,
        )
    except FileNotFoundError as exc:
        raise ValueError("local repository tasks require Git") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError("Git repository operation failed: " + exc.stderr.decode(errors="replace").strip()) from exc
    return result.stdout


def git_mode(mode: int) -> int:
    """Normalize a file mode to the executable bit represented in Git."""
    return 0o755 if mode & 0o111 else 0o644


def archive_paths(archive: bytes) -> tuple[str, ...]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
        return tuple(member.name for member in source if member.isfile() or member.issym())


def capture_git(
    root: Path,
    limit: int,
    includes: tuple[str, ...] = (),
    baseline_paths: tuple[str, ...] = (),
    allow_ignored_submodules: bool = False,
    allow_contained_symlinks: bool = False,
) -> bytes:
    """Two complete reads plus Git-state checks detect unstable source captures."""
    if Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel")).strip()).resolve() != root:
        raise ValueError("repository must be the Git worktree root")
    if _git(root, "rev-parse", "--is-bare-repository").strip() != b"false":
        raise ValueError("bare repositories are unsupported")
    gitdir = Path(os.fsdecode(_git(root, "rev-parse", "--absolute-git-dir")).strip())
    if (gitdir / "info" / "sparse-checkout").exists() or any(
        entry[:2] in (b"S ", b"s ") for entry in _git(root, "ls-files", "-v", "-z").split(b"\0")
    ):
        raise ValueError("sparse checkouts are unsupported")

    def git_state() -> tuple[bytes, bytes, frozenset[bytes]]:
        # Include metadata, not merely status summaries: staged blobs may change
        # without changing a file's porcelain status.
        state = (
            _git(root, "symbolic-ref", "-q", "HEAD")
            if (gitdir / "HEAD").read_bytes().startswith(b"ref:")
            else b"detached"
        )
        state += (gitdir / "HEAD").read_bytes()
        state += _git(root, "rev-parse", "--verify", "HEAD")
        state += (gitdir / "index").read_bytes() if (gitdir / "index").exists() else b""
        entries = _git(root, "ls-files", "--stage", "-z")
        ignored_submodules: set[bytes] = set()
        for entry in entries.split(b"\0"):
            if not entry:
                continue
            if entry.split(b"\t")[0].split()[-1] != b"0":
                raise ValueError("submodules and unmerged indexes are unsupported")
            if entry.startswith(b"160000 "):
                name = entry.split(b"\t", 1)[1]
                relative = Path(os.fsdecode(name))
                item = root / relative
                if (
                    not allow_ignored_submodules
                    or relative.is_absolute()
                    or ".." in relative.parts
                    or any(parent.is_symlink() for parent in [item, *list(item.parents)[: len(relative.parts) - 1]])
                    or (item.exists() and not item.is_dir())
                ):
                    raise ValueError("submodules and unmerged indexes are unsupported")
                # Submodule contents belong to another repository and are not part of
                # the delivered patch. Ignore them whether or not they are populated;
                # only the superproject's gitlink itself is tracked.
                ignored_submodules.add(name)
        names = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
        return state + entries, names, frozenset(ignored_submodules)

    def read() -> tuple[bytes, bytes]:
        state, raw_names, ignored_submodules = git_state()
        names = (
            (set(raw_names.split(b"\0")) | {os.fsencode(name) for name in baseline_paths}) - {b""} - ignored_submodules
        )
        for pattern in includes:
            relative = Path(pattern)
            if any(
                relative == Path(os.fsdecode(name)) or relative in Path(os.fsdecode(name)).parents
                for name in ignored_submodules
            ):
                raise ValueError("include paths cannot contain an uninitialized submodule")
            if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts or not relative.parts:
                raise ValueError("include paths must be explicit repository-relative paths outside .git")
            item = root / relative
            if not item.exists() and any(
                relative == Path(os.fsdecode(name)) or relative in Path(os.fsdecode(name)).parents for name in names
            ):
                continue  # a tracked explicit include may have been deleted
            if not item.exists() or item.is_symlink():
                raise ValueError("include path must exist and cannot be a symlink")
            candidates = [item, *item.rglob("*")] if item.is_dir() else [item]
            for candidate in candidates:
                if ".git" in candidate.relative_to(root).parts:
                    raise ValueError("nested Git repositories are unsupported")
                if not candidate.is_dir() or candidate.is_symlink():
                    names.add(os.fsencode(candidate.relative_to(root)))
        buffer = io.BytesIO()
        total = 0
        observed: dict[Path, tuple[int, ...] | None] = {}

        def signature(item: Path) -> tuple[int, ...] | None:
            try:
                value = item.lstat()
                return (value.st_ino, value.st_size, value.st_mode, value.st_mtime_ns, value.st_ctime_ns)
            except FileNotFoundError:
                return None

        with tarfile.open(fileobj=buffer, mode="w") as archive:
            directories: set[str] = set()
            for raw in sorted(names):
                name = os.fsdecode(raw)
                relative = Path(name)
                if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts:
                    raise ValueError("unsupported Git path")
                item = root / relative
                if any(parent.is_symlink() for parent in list(item.parents)[: len(relative.parts) - 1]):
                    raise ValueError("symlinks are unsupported in local repository inputs")
                try:
                    before = item.lstat()
                except FileNotFoundError:
                    observed[item] = None
                    continue  # tracked deletion belongs in the actual baseline
                if stat.S_ISLNK(before.st_mode):
                    if not allow_contained_symlinks:
                        raise ValueError("symlinks are unsupported in local repository inputs")
                    target = os.readlink(item)
                    if os.path.isabs(target) or not (item.parent / target).resolve().is_relative_to(root):
                        raise ValueError("repository symlink escapes its workspace: " + name)
                    observed[item] = signature(item)
                    total += len(os.fsencode(target))
                    if total > limit:
                        raise ValueError("repository exceeds workspace limit")
                    for parent in reversed(relative.parents):
                        if parent == Path(".") or str(parent) in directories:
                            continue
                        info = tarfile.TarInfo(str(parent))
                        info.type = tarfile.DIRTYPE
                        info.mode = 0o755
                        archive.addfile(info)
                        directories.add(str(parent))
                    info = tarfile.TarInfo(name)
                    info.type = tarfile.SYMTYPE
                    info.linkname = target
                    info.mode = 0o777
                    archive.addfile(info)
                    continue
                if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                    raise ValueError("only regular files are supported in local repository inputs: " + name)
                total += before.st_size
                if total > limit:
                    raise ValueError("repository exceeds workspace limit")
                observed[item] = signature(item)
                with item.open("rb") as stream:
                    content = stream.read(limit + 1)
                if len(content) != before.st_size or (
                    item.stat().st_mtime_ns,
                    item.stat().st_ctime_ns,
                    item.stat().st_ino,
                    item.stat().st_mode,
                ) != (before.st_mtime_ns, before.st_ctime_ns, before.st_ino, before.st_mode):
                    raise ValueError("repository changed during baseline capture; retry")
                for parent in reversed(relative.parents):
                    if parent == Path(".") or str(parent) in directories:
                        continue
                    info = tarfile.TarInfo(str(parent))
                    info.type = tarfile.DIRTYPE
                    info.mode = 0o755
                    archive.addfile(info)
                    directories.add(str(parent))
                info = tarfile.TarInfo(name)
                info.size = len(content)
                info.mode = git_mode(before.st_mode)
                archive.addfile(info, io.BytesIO(content))
                if buffer.tell() > limit + 8 * 1024**2:
                    raise ValueError("repository archive exceeds workspace limit")
        if git_state() != (state, raw_names, ignored_submodules) or any(
            signature(item) != value for item, value in observed.items()
        ):
            raise ValueError("repository changed during baseline capture; retry")
        return state + raw_names + repr(observed).encode(), buffer.getvalue()

    first_state, first = read()
    second_state, second = read()
    if first_state != second_state or first != second:
        raise ValueError("repository changed during baseline capture; retry")
    return first


def prepare_worktree(archive: bytes, directory: Path) -> Path:
    """Retain a real detached worktree and its immutable content baseline."""
    directory.mkdir(parents=True, exist_ok=False)
    (directory / "baseline.tar").write_bytes(archive)
    gitdir = directory / "repository.git"
    _git(directory, "init", "--bare", "--quiet", str(gitdir))
    (gitdir / "info" / "attributes").write_text("* -filter -diff -text -ident -working-tree-encoding -eol\n")
    staging = directory / "seed"
    staging.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
        extract_task_archive(source, staging)
    options = (f"--git-dir={gitdir}", f"--work-tree={staging}")
    _git(directory, *options, "add", "--all", "--force", "--", ".")
    tree = _git(directory, *options, "write-tree").strip().decode("ascii")
    commit = (
        _git(directory, f"--git-dir={gitdir}", "commit-tree", tree, data=b"actual working content\n")
        .strip()
        .decode("ascii")
    )
    workspace = directory / "workspace"
    _git(directory, f"--git-dir={gitdir}", "worktree", "add", "--quiet", "--detach", str(workspace), commit)
    # Checkout filters are disabled; restore exact bytes and modes as captured.
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
        extract_task_archive(source, workspace)
    shutil.rmtree(staging)
    (directory / "baseline.json").write_text(
        json.dumps(
            {
                "commit": commit,
                "sha256": hashlib.sha256(archive).hexdigest(),
                "workspace": str(workspace),
            }
        )
    )
    return workspace
