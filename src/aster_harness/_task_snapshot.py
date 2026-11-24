"""Capture immutable, bounded repository views for task investigations."""

from __future__ import annotations

import asyncio
import posixpath
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ._task_docker import DockerError, run_docker
from .abort import AbortSignal


class SnapshotCleanupError(DockerError):
    """A snapshot or its staging file could not be confirmed removed."""


@dataclass(frozen=True)
class RepositorySnapshot:
    """A quota-accounted archive whose integrity is checked on every read."""

    container: str
    path: str
    version: str
    timeout_seconds: float

    async def read(
        self, path: str, limit: int, signal: AbortSignal | None, on_stop: Callable[[], Awaitable[None]]
    ) -> bytes:
        if not path or path.startswith("/") or "\\" in path:
            raise ValueError("snapshot path must be relative to the repository")
        normalized = posixpath.normpath(path)
        if normalized in (".", "..") or normalized.startswith("../"):
            raise ValueError("snapshot path must be relative to the repository")
        script = """import hashlib, io, posixpath, sys, tarfile
data = open(sys.argv[1], 'rb').read()
if hashlib.sha256(data).hexdigest() != sys.argv[2]: raise ValueError('snapshot integrity check failed')
with tarfile.open(fileobj=io.BytesIO(data), mode='r:*') as archive:
    entries = [e for e in archive if posixpath.normpath(e.name) == sys.argv[3]]
    if len(entries) != 1 or not entries[0].isfile(): raise ValueError('snapshot path is unavailable or not a regular file')
    if entries[0].size > int(sys.argv[4]): raise ValueError('snapshot file exceeds output limit')
    f = archive.extractfile(entries[0])
    if f is None: raise ValueError('snapshot file is unavailable')
    sys.stdout.buffer.write(f.read())
"""
        code, output, error = await run_docker(
            [
                "exec",
                "--user",
                "0:0",
                "--workdir",
                "/",
                "--env",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                self.container,
                "python",
                "-I",
                "-c",
                script,
                self.path,
                self.version,
                normalized,
                str(limit),
            ],
            limit=limit + 4096,
            timeout_seconds=self.timeout_seconds,
            signal=signal,
            on_stop=on_stop,
        )
        if code:
            raise DockerError("snapshot read failed: " + error.decode(errors="replace"))
        return output

    async def cleanup(self) -> None:
        code, _, error = await run_docker(
            ["exec", "--user", "0:0", "--workdir", "/", self.container, "/bin/rm", "-f", self.path],
            timeout_seconds=self.timeout_seconds,
        )
        if code:
            raise DockerError("snapshot cleanup failed: " + error.decode(errors="replace"))


async def capture_snapshot(
    container: str,
    limit: int,
    timeout_seconds: float,
    signal: AbortSignal | None,
    on_stop: Callable[[], Awaitable[None]],
) -> RepositorySnapshot:
    """Capture at the sequential tool boundary, refusing unexpected processes."""
    snapshot_id = uuid.uuid4().hex
    path = "/snapshots/" + snapshot_id + ".tar"
    stage = "/workspace/.task-snapshot-" + snapshot_id + ".tar"
    script = """import hashlib, os, sys, tarfile
path, limit = sys.argv[1], int(sys.argv[2])
others = [p for p in os.listdir('/proc') if p.isdigit() and int(p) not in (1, os.getpid())]
if others: raise RuntimeError('snapshot requires a quiescent task container')
class Limited:
    def __init__(self, file): self.file, self.size = file, 0
    def write(self, data):
        self.size += len(data)
        if self.size > limit: raise ValueError('snapshot exceeds configured limit')
        return self.file.write(data)
    def flush(self): self.file.flush()
try:
    names = sorted(os.listdir('/workspace'))
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644), 'wb') as f:
        with tarfile.open(fileobj=Limited(f), mode='w|', dereference=False) as archive:
            for name in names:
                archive.add('/workspace/' + name, arcname=name, recursive=True)
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        while chunk := f.read(65536): digest.update(chunk)
    print(digest.hexdigest())
except BaseException:
    try: os.unlink(path)
    except FileNotFoundError: pass
    raise
"""
    code, output, error = await run_docker(
        [
            "exec",
            "--workdir",
            "/",
            "--env",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            container,
            "python",
            "-I",
            "-c",
            script,
            stage,
            str(limit),
        ],
        timeout_seconds=timeout_seconds,
        signal=signal,
        on_stop=on_stop,
    )
    if code:
        await _remove_stage(container, stage, timeout_seconds)
        raise DockerError("cannot capture task snapshot: " + error.decode(errors="replace"))
    version = output.decode().strip()
    try:
        if len(version) != 64 or any(c not in "0123456789abcdef" for c in version):
            raise DockerError("snapshot did not return a valid version")
        copy = """import hashlib, os, sys
source, target, expected = sys.argv[1:]
digest = hashlib.sha256()
try:
    with open(source, 'rb') as src, os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as dst:
        while chunk := src.read(65536):
            digest.update(chunk)
            dst.write(chunk)
    if digest.hexdigest() != expected: raise ValueError('snapshot changed during capture')
except BaseException:
    try: os.unlink(target)
    except FileNotFoundError: pass
    raise
"""
        code, _, error = await run_docker(
            [
                "exec",
                "--user",
                "0:0",
                "--workdir",
                "/",
                "--env",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                container,
                "python",
                "-I",
                "-c",
                copy,
                stage,
                path,
                version,
            ],
            timeout_seconds=timeout_seconds,
            signal=signal,
            on_stop=on_stop,
        )
        if code:
            raise DockerError("cannot protect task snapshot: " + error.decode(errors="replace"))
        return RepositorySnapshot(container, path, version, timeout_seconds)
    finally:
        await _remove_stage(container, stage, timeout_seconds)


async def _remove_stage(container: str, path: str, timeout_seconds: float) -> None:
    try:
        code, _, error = await run_docker(["exec", container, "/bin/rm", "-f", path], timeout_seconds=timeout_seconds)
        if code:
            raise DockerError(error.decode(errors="replace"))
    except (Exception, asyncio.CancelledError) as exc:
        raise SnapshotCleanupError("snapshot staging cleanup failed: " + str(exc)) from exc
