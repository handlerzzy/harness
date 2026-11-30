"""Docker primitives for repository tasks; no host shell fallback."""

from __future__ import annotations

import asyncio
import os
import posixpath
import sys
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from .abort import AbortSignal
from .harness.types import ExecutionError, FileError, Result, err, ok

# This program runs inside the task container. Paths are checked after resolving
# symlinks, so the file tools cannot leave the selected workspace.
_FILE_PROGRAM = r"""
import os, pathlib, sys
op, name = sys.argv[1:3]
root = pathlib.Path('/workspace')
p = pathlib.Path(name)
if not p.is_absolute(): p = root / p
p = p.resolve(strict=False)
if p != root and root not in p.parents: raise ValueError('path outside workspace')
if op in ('read', 'evidence'):
    if op == 'evidence' and not p.is_file():
        sys.stdout.buffer.write(b'O' if p.exists() else b'M')
        sys.exit(0)
    with p.open('rb') as f:
        data = f.read(int(sys.argv[3]) + 1)
    if len(data) > int(sys.argv[3]): raise ValueError('file exceeds output limit')
    if op == 'evidence': sys.stdout.buffer.write(b'F')
    sys.stdout.buffer.write(data)
elif op in ('write', 'append'):
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('wb' if op == 'write' else 'ab') as f:
        while True:
            chunk = sys.stdin.buffer.read(65536)
            if not chunk: break
            f.write(chunk)
"""


# The monitor traces a shell and its descendants without additional capabilities.
# It reports ENOSPC/EDQUOT even if the command suppresses stderr and deletes files.
_TRACE_PROGRAM = r"""
import ctypes, os, signal, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.ptrace.restype = ctypes.c_long
class SyscallInfo(ctypes.Structure):
    _fields_ = [('op', ctypes.c_ubyte), ('pad', ctypes.c_ubyte * 3), ('arch', ctypes.c_uint),
                ('instruction_pointer', ctypes.c_ulonglong), ('stack_pointer', ctypes.c_ulonglong),
                ('return_value', ctypes.c_longlong), ('is_error', ctypes.c_ubyte),
                ('remainder', ctypes.c_ubyte * 55)]
def trace(request, pid, addr=0, data=0):
    result = libc.ptrace(request, pid, addr, data)
    if result == -1:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    return result
def syscall_result(pid):
    info = SyscallInfo()
    trace(0x420e, pid, ctypes.sizeof(info), ctypes.byref(info))
    return info.return_value if info.op == 2 and info.is_error else 0
nonce = sys.stdin.readline().strip()
command = sys.argv[1]
null_fd = os.open('/dev/null', os.O_RDONLY)
os.dup2(null_fd, 0)
os.close(null_fd)
quota = False
status_code = 125
try:
    read_fd, write_fd = os.pipe()
    root = os.fork()
    if root == 0:
        os.close(write_fd)
        if os.read(read_fd, 1) != b'x':
            os._exit(125)
        os.close(read_fd)
        os.execl('/bin/sh', 'sh', '-c', command)
    os.close(read_fd)
    # TRACESYSGOOD, TRACEFORK, TRACEVFORK, TRACECLONE, TRACEEXEC, EXITKILL.
    trace(0x4206, root, 0, 0x1 | 0x2 | 0x4 | 0x8 | 0x10 | 0x100000)  # SEIZE
    trace(0x4207, root)  # INTERRUPT
    os.waitpid(root, 0x40000000)
    trace(24, root)
    os.write(write_fd, b'x')
    os.close(write_fd)
    while True:
        try:
            pid, status = os.waitpid(-1, 0x40000000)  # __WALL
        except ChildProcessError:
            break
        if os.WIFEXITED(status) or os.WIFSIGNALED(status):
            if os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGBUS:
                quota = True
            if pid == root:
                status_code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 128 + os.WTERMSIG(status)
                # EXITKILL tears down any remaining traced background children.
                break
            continue
        if not os.WIFSTOPPED(status):
            continue
        sig = os.WSTOPSIG(status)
        event = status >> 16
        if sig == signal.SIGTRAP | 0x80:
            if syscall_result(pid) in (-28, -122):
                quota = True
            sig = 0
        elif event == 128 and sig in (signal.SIGSTOP, signal.SIGTSTP, signal.SIGTTIN, signal.SIGTTOU):
            trace(0x4208, pid)  # LISTEN preserves group-stop until SIGCONT.
            continue
        elif event:
            sig = 0
        elif sig == signal.SIGBUS:
            quota = True
        try:
            trace(24, pid, 0, sig)
        except ProcessLookupError:
            pass
except BaseException as exc:
    print('Command monitor failed: ' + str(exc), file=sys.stderr)
    print('\n' + nonce + ':error', file=sys.stderr, flush=True)
    sys.exit(125)
print('\n' + nonce + ':' + ('quota' if quota else 'ok'), file=sys.stderr, flush=True)
sys.exit(status_code)
"""


class DockerError(RuntimeError):
    pass


async def run_docker(
    args: list[str],
    *,
    data: bytes | None = None,
    limit: int = 1024 * 1024,
    timeout_seconds: float = 30,
    on_stdout: Callable[[str], object] | None = None,
    on_stderr: Callable[[str], object] | None = None,
    signal: AbortSignal | None = None,
    on_stop: Callable[[], Any] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run the Docker CLI with bounded output and a deadline."""
    if signal is not None and signal.aborted:
        raise DockerError("aborted")
    docker_env = dict(os.environ)
    docker_env.pop("DOCKER_CONTEXT", None)
    docker_env["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    # Gate Docker dispatch until the subprocess is created and the signal can
    # be checked again. The helper cannot run Docker while the gate is closed.
    gate_read, gate_write = os.pipe()
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            "import os,sys; fd=int(sys.argv[1]); go=os.read(fd,1); os.close(fd); "
            "os.execvpe(sys.argv[2],sys.argv[2:],os.environ) if go == b'1' else None",
            str(gate_read),
            "docker",
            *args,
            stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=docker_env,
            pass_fds=(gate_read,),
        )
    except BaseException:
        os.close(gate_write)
        raise
    finally:
        os.close(gate_read)
    try:
        if signal is None or not signal.aborted:
            os.write(gate_write, b"1")
    finally:
        os.close(gate_write)
    size = 0
    overflow = False
    cancelled = False
    stdout: list[bytes] = []
    stderr: list[bytes] = []

    async def pump(reader: asyncio.StreamReader, chunks: list[bytes], callback: Callable[[str], object] | None) -> None:
        nonlocal size, overflow
        while part := await reader.read(65536):
            size += len(part)
            if size > limit:
                overflow = True
                if process.returncode is None:
                    process.kill()
                return
            chunks.append(part)
            if callback:
                callback(part.decode("utf-8", errors="replace"))

    async def feed() -> None:
        if data is not None and process.stdin:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

    async def finish() -> None:
        assert process.stdout and process.stderr
        await asyncio.gather(pump(process.stdout, stdout, on_stdout), pump(process.stderr, stderr, on_stderr), feed())
        await process.wait()

    def abort() -> None:
        nonlocal cancelled
        cancelled = True
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

    remove = signal.add_callback(abort) if signal else lambda: None
    if signal and signal.aborted:
        abort()
    try:
        try:
            await asyncio.wait_for(finish(), timeout_seconds)
        except (TimeoutError, asyncio.CancelledError):
            abort()
            if on_stop:
                await on_stop()
            await process.wait()
            raise
        if overflow or cancelled:
            if on_stop:
                await on_stop()
            raise DockerError("output limit exceeded" if overflow else "aborted")
        return process.returncode or 0, b"".join(stdout), b"".join(stderr)
    finally:
        remove()
        if process.returncode is None:
            process.kill()
            await process.wait()


class DockerTaskEnv:
    cwd = "/workspace"

    def __init__(
        self, container: str, *, output_limit: int, command_timeout: float, workspace_limit: int = 64 * 1024**2
    ) -> None:
        self.container = container
        self.output_limit = output_limit
        self.command_timeout = command_timeout
        self.workspace_limit = workspace_limit
        self.interrupted_archive: bytes | None = None
        self.interrupted_export_error: str | None = None
        self.output_paths: list[str] = []
        self.fatal_error: str | None = None
        self._stop_lock = asyncio.Lock()
        self._stopped = False

    @property
    def stopped(self) -> bool:
        return self._stopped

    async def stop(self) -> None:
        async with self._stop_lock:
            if self._stopped:
                return
            try:
                code, output, error = await run_docker(
                    ["exec", self.container, "tar", "-cf", "-", "-C", "/workspace", "."],
                    limit=self.workspace_limit + 8 * 1024**2,
                    timeout_seconds=min(self.command_timeout, 5),
                )
                if code:
                    raise DockerError(error.decode(errors="replace"))
                self.interrupted_archive = output
            except Exception as exc:
                self.interrupted_export_error = str(exc)
            code, _, error = await run_docker(["kill", self.container], timeout_seconds=15)
            if code:
                raise DockerError(f"could not stop task container: {error.decode(errors='replace')}")
            self._stopped = True

    async def check_workspace_capacity(self) -> None:
        code, output, error = await run_docker(
            [
                "exec",
                self.container,
                "python",
                "-I",
                "-c",
                "import os; s=os.statvfs('/workspace'); print(s.f_bavail, s.f_favail)",
            ],
            timeout_seconds=self.command_timeout,
        )
        if code:
            raise DockerError("cannot check workspace capacity: " + error.decode(errors="replace"))
        blocks, inodes = (int(value) for value in output.split())
        if blocks == 0 or inodes == 0:
            self.fatal_error = "workspace storage capacity exhausted"

    async def resource_events(self) -> tuple[int, int, int]:
        script = (
            "from pathlib import Path; "
            "m=dict(line.split() for line in Path('/sys/fs/cgroup/memory.events').read_text().splitlines()); "
            "p=dict(line.split() for line in Path('/sys/fs/cgroup/pids.events').read_text().splitlines()); "
            "print(m['oom'], m['oom_kill'], p['max'])"
        )
        code, output, error = await run_docker(
            ["exec", self.container, "python", "-I", "-c", script], timeout_seconds=self.command_timeout
        )
        if code:
            raise DockerError("cannot check resource events: " + error.decode(errors="replace"))
        oom, killed, pids = (int(value) for value in output.split())
        return oom, killed, pids

    async def _file(self, op: str, path: str, data: bytes | None, signal: AbortSignal | None) -> bytes:
        if data is not None and len(data) > self.output_limit:
            raise DockerError("file input exceeds limit")
        code, output, error = await run_docker(
            ["exec", "-i", self.container, "python", "-I", "-c", _FILE_PROGRAM, op, path, str(self.output_limit)],
            data=data,
            limit=self.output_limit + 1,
            timeout_seconds=self.command_timeout,
            signal=signal,
            on_stop=self.stop,
        )
        if code:
            raise DockerError(error.decode(errors="replace"))
        return output

    async def absolute_path(self, path: str, _abort_signal: AbortSignal | None = None) -> Result[str, FileError]:
        return ok(posixpath.normpath(posixpath.join(self.cwd, path)))

    async def read_binary_file(self, path: str, signal: AbortSignal | None = None) -> Result[bytes, FileError]:
        try:
            return ok(await self._file("read", path, None, signal))
        except (DockerError, OSError, TimeoutError) as exc:
            return err(FileError("unknown", str(exc), path, exc))

    async def read_evidence(self, path: str, signal: AbortSignal | None = None) -> bytes:
        """Return a tagged current file, missing path, or non-file entry."""
        return await self._file("evidence", path, None, signal)

    async def read_text_file(self, path: str, signal: AbortSignal | None = None) -> Result[str, FileError]:
        result = await self.read_binary_file(path, signal)
        return ok(result["value"].decode("utf-8", errors="replace")) if result["ok"] else result

    async def write_file(
        self, path: str, content: str | bytes, signal: AbortSignal | None = None
    ) -> Result[None, FileError]:
        try:
            await self._file("write", path, content.encode() if isinstance(content, str) else content, signal)
            return ok(None)
        except (DockerError, OSError, TimeoutError) as exc:
            if "[Errno 28]" in str(exc) or "[Errno 122]" in str(exc):
                self.fatal_error = str(exc)
            return err(FileError("unknown", str(exc), path, exc))

    async def append_file(
        self, path: str, content: str | bytes, signal: AbortSignal | None = None
    ) -> Result[None, FileError]:
        try:
            await self._file("append", path, content.encode() if isinstance(content, str) else content, signal)
            return ok(None)
        except (DockerError, OSError, TimeoutError) as exc:
            if "[Errno 28]" in str(exc) or "[Errno 122]" in str(exc):
                self.fatal_error = str(exc)
            return err(FileError("unknown", str(exc), path, exc))

    async def create_temp_file(self, options: Mapping[str, Any] | None = None) -> Result[str, FileError]:
        # Capture logs remain within the bounded workspace and use unpredictable names.
        path = f"/workspace/.task-output-{uuid.uuid4().hex}.log"
        self.output_paths.append(path)
        return ok(path)

    async def exec(
        self, command: str, options: Mapping[str, Any] | None = None
    ) -> Result[dict[str, Any], ExecutionError]:
        options = options or {}
        requested = options.get("timeout")
        timeout = min(float(requested), self.command_timeout) if requested is not None else self.command_timeout
        try:
            before = await self.resource_events()
            nonce = "aster-monitor-" + uuid.uuid4().hex
            code, stdout, stderr = await run_docker(
                ["exec", "-i", "-w", self.cwd, self.container, "python", "-I", "-c", _TRACE_PROGRAM, command],
                data=(nonce + "\n").encode(),
                limit=self.output_limit,
                timeout_seconds=timeout,
                signal=options.get("abortSignal"),
                on_stop=self.stop,
                on_stdout=options.get("onStdout"),
            )
            output, separator, marker = stderr.rpartition(b"\n" + nonce.encode() + b":")
            if not separator or marker not in (b"ok\n", b"quota\n", b"error\n"):
                raise DockerError("command storage monitor did not finish")
            if marker == b"error\n":
                raise DockerError("command storage monitor failed: " + output.decode(errors="replace"))
            stderr = output
            if callback := options.get("onStderr"):
                callback(stderr.decode("utf-8", errors="replace"))
            if marker == b"quota\n":
                self.fatal_error = "task storage quota exhausted or a process received SIGBUS"
            await self.check_workspace_capacity()
            after = await self.resource_events()
            if any(current > previous for previous, current in zip(before, after, strict=True)):
                event_error = "task memory or process limit was exhausted"
                self.fatal_error = f"{self.fatal_error}; {event_error}" if self.fatal_error else event_error
            return ok(
                {"stdout": stdout.decode(errors="replace"), "stderr": stderr.decode(errors="replace"), "exitCode": code}
            )
        except (DockerError, OSError, TimeoutError) as exc:
            error_code = (
                "timeout" if isinstance(exc, TimeoutError) else ("aborted" if str(exc) == "aborted" else "unknown")
            )
            self.fatal_error = f"{error_code}: {exc}"
            return err(ExecutionError(error_code, str(exc), exc))
