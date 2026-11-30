"""Create a bounded Git patch without using or modifying the source repository."""

from __future__ import annotations

import os
import selectors
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from ._task_archive import extract_task_archive


def create_patch(baseline: Path, workspace: Path, destination: Path, limit: int) -> str:
    with tempfile.TemporaryDirectory(prefix="aster-patch-") as temporary:
        root = Path(temporary)
        original = root / "baseline"
        original.mkdir()
        with tarfile.open(baseline) as archive:
            extract_task_archive(archive, original)
        for tree in (original, workspace):
            for directory, dirs, files in os.walk(tree, followlinks=False):
                if ".git" in dirs or ".git" in files:
                    raise ValueError("patch cannot represent .git entries")
                for name in dirs + files:
                    item = Path(directory) / name
                    if not (item.is_symlink() or item.is_dir() or item.is_file()):
                        raise ValueError(f"patch cannot represent special file: {item.relative_to(tree)}")
                    if item.is_file() and not item.is_symlink() and item.stat().st_nlink > 1:
                        raise ValueError(f"patch cannot represent hard links: {item.relative_to(tree)}")
                if not dirs and not files and Path(directory) != tree:
                    raise ValueError(f"patch cannot represent empty directory: {Path(directory).relative_to(tree)}")
        for directory, dirs, files in os.walk(workspace, followlinks=False):
            for name in dirs + files:
                current = Path(directory) / name
                if current.is_symlink():
                    continue
                previous = original / current.relative_to(workspace)
                new_mode = stat.S_IMODE(current.stat().st_mode)
                if previous.exists() and not previous.is_symlink() and previous.is_dir() == current.is_dir():
                    old_mode = stat.S_IMODE(previous.stat().st_mode)
                    if current.is_dir() and old_mode != new_mode:
                        raise ValueError(
                            f"patch cannot represent directory permissions: {current.relative_to(workspace)}"
                        )
                    if (
                        current.is_file()
                        and old_mode != new_mode
                        and (old_mode & ~0o111 != new_mode & ~0o111 or new_mode not in (0o644, 0o755))
                    ):
                        raise ValueError(f"patch cannot represent file permissions: {current.relative_to(workspace)}")
                elif new_mode not in ((0o755,) if current.is_dir() else (0o644, 0o755)):
                    raise ValueError(f"patch cannot represent file permissions: {current.relative_to(workspace)}")
        gitdir = root / "git"
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Task baseline",
            "GIT_AUTHOR_EMAIL": "task@invalid",
            "GIT_COMMITTER_NAME": "Task baseline",
            "GIT_COMMITTER_EMAIL": "task@invalid",
        }

        def git(tree: Path, *args: str, data: bytes | None = None) -> bytes:
            command = ["git", f"--git-dir={gitdir}", f"--work-tree={tree}", *args]
            return subprocess.run(
                command,
                input=data,
                capture_output=True,
                check=True,
                env=environment,
                timeout=60,
            ).stdout

        subprocess.run(["git", "init", "--bare", "--quiet", str(gitdir)], check=True, env=environment, timeout=60)
        (gitdir / "info" / "attributes").write_text("* -filter -diff -text -ident -working-tree-encoding -eol\n")
        git(original, "add", "--all", "--force", "--", ".")
        tree_id = git(original, "write-tree").strip().decode("ascii")
        commit = git(original, "commit-tree", tree_id, data=b"task baseline\n").strip().decode("ascii")
        git(workspace, "add", "--all", "--force", "--", ".")

        def diff(option: str) -> bytes:
            command = [
                "git",
                f"--git-dir={gitdir}",
                f"--work-tree={workspace}",
                "-c",
                "core.quotePath=true",
                "diff",
                "--cached",
                option,
                "--no-ext-diff",
                "--no-renames",
                commit,
                "--",
            ]
            with subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment
            ) as process:
                assert process.stdout is not None
                chunks = bytearray()
                deadline = time.monotonic() + 60
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        while True:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0 or not selector.select(remaining):
                                raise TimeoutError("patch generation timed out")
                            chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(chunks)))
                            if not chunk:
                                break
                            chunks.extend(chunk)
                            if len(chunks) > limit:
                                raise ValueError("patch output exceeds configured limit")
                    if process.wait(timeout=max(0.001, deadline - time.monotonic())):
                        raise ValueError("patch generation failed")
                except BaseException:
                    if process.poll() is None:
                        process.kill()
                    process.wait()
                    raise
                return bytes(chunks)

        patch = diff("--binary")
        summary = diff("--stat")
        destination.write_bytes(patch)
        return summary.decode("utf-8", errors="replace")
