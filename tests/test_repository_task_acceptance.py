from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from aster_harness.repository_task import TaskConfig, start_task

from .test_sdk import chunk, sse
from .test_sdk_tools import call, tool_chunk


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_task_runs_coding_tools_in_a_disposable_copy(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.txt").write_text("before\n")
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        replies = [
            sse(tool_chunk(call(0, '{"path":"note.txt"}', call_id="read-1", name="read"), finish="tool_calls")),
            sse(
                tool_chunk(
                    call(0, '{"path":"note.txt","content":"after\\n"}', call_id="write-1", name="write"),
                    finish="tool_calls",
                )
            ),
            sse(tool_chunk(call(0, '{"command":"cat note.txt"}', call_id="bash-1", name="bash"), finish="tool_calls")),
            sse(chunk("done", finish="stop")),
        ]
        return httpx.Response(200, content=replies[len(requests) - 1])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Change note",
                api_key="test-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        events = []
        task.subscribe(events.append)
        result = await task.result()

    assert result.reason == "completed", result.error
    assert (source / "note.txt").read_text() == "before\n"
    assert (result.workspace / "note.txt").read_text() == "after\n"
    assert "before" in requests[1]["messages"][-1]["content"]
    assert "after" in requests[3]["messages"][-1]["content"]
    assert {event.get("tool_call_id") for event in events} >= {"read-1", "write-1", "bash-1"}
    assert result.trace and result.trace_complete
    trace = [json.loads(line) for line in result.trace.read_text().splitlines()]
    assert trace[0]["type"] == "task_start"
    assert trace[-1]["type"] == "task_end" and trace[-1]["reason"] == "completed"
    assert {event.get("tool_call_id") for event in trace} >= {"read-1", "write-1", "bash-1"}


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_task_blocks_host_paths_network_and_model_credentials(tmp_path: Path) -> None:
    import shlex
    import socket

    source = tmp_path / "source"
    source.mkdir()
    sentinel = tmp_path / "host-sentinel"
    sentinel.write_text("untouched")
    (source / "escape").symlink_to(sentinel)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(0.1)
    port = server.getsockname()[1]
    requests = []
    probe = (
        "import os,socket; "
        "s=socket.socket(); s.settimeout(1); "
        f"print('network=',s.connect_ex(('127.0.0.1',{port}))); "
        f"print('credential=', ''.join(map(chr, {list(map(ord, 'model-credential-sentinel'))})) in str(dict(os.environ))); "
        "print('socket=',os.path.exists('/var/run/docker.sock'))"
    )
    command = f"python -c {shlex.quote(probe)}; rm escape"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        replies = [
            sse(
                tool_chunk(
                    call(0, json.dumps({"path": "escape", "content": "changed"}), call_id="escape", name="write"),
                    finish="tool_calls",
                )
            ),
            sse(
                tool_chunk(call(0, json.dumps({"command": command}), call_id="probe", name="bash"), finish="tool_calls")
            ),
            sse(chunk("done", finish="stop")),
        ]
        return httpx.Response(200, content=replies[len(requests) - 1])

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            task = await start_task(
                TaskConfig(
                    repository=source,
                    storage_dir=tmp_path / "tasks",
                    image=os.environ["TASK_DOCKER_IMAGE"],
                    goal="Run probes",
                    api_key="model-credential-sentinel",
                    base_url="https://example.invalid/v1",
                    model_id="test",
                    context_window=4096,
                    max_tokens=128,
                    http_client=client,
                )
            )
            result = await task.result()
        assert result.reason == "completed", result.error
        assert sentinel.read_text() == "untouched"
        assert "path outside workspace" in requests[1]["messages"][-1]["content"]
        output = requests[2]["messages"][-1]["content"]
        assert "network= 0" not in output
        assert "credential= False" in output
        assert "socket= False" in output
        with pytest.raises(TimeoutError):
            server.accept()
    finally:
        server.close()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_cancel_stops_container_and_command(tmp_path: Path) -> None:
    import asyncio

    source = tmp_path / "source"
    source.mkdir()
    started = asyncio.Event()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert calls == 1
        command = "echo ready > ready; sleep 60 & wait"
        return httpx.Response(
            200,
            content=sse(
                tool_chunk(call(0, json.dumps({"command": command}), call_id="hang", name="bash"), finish="tool_calls")
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Run a command",
                api_key="test",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        task.subscribe(lambda event: started.set() if event["type"] == "tool_execution_start" else None)
        await asyncio.wait_for(started.wait(), 10)
        container = "aster-task-" + task.task_id

        async def wait_for_ready() -> None:
            while True:
                p = await asyncio.create_subprocess_exec("docker", "exec", container, "test", "-e", "/workspace/ready")
                if await p.wait() == 0:
                    return
                await asyncio.sleep(0.05)

        await asyncio.wait_for(wait_for_ready(), 10)
        top = await asyncio.create_subprocess_exec(
            "docker",
            "top",
            container,
            "-eo",
            "pid,args",
            stdout=asyncio.subprocess.PIPE,
        )
        top_output, _ = await top.communicate()
        assert top.returncode == 0
        sleep_pids = [int(line.split()[0]) for line in top_output.decode().splitlines()[1:] if "sleep 60" in line]
        assert sleep_pids
        await asyncio.wait_for(task.cancel(), 10)
        result = await asyncio.wait_for(task.result(), 10)
        assert result.reason == "cancelled", result.error
        p = await asyncio.create_subprocess_exec(
            "docker", "inspect", container, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        assert await p.wait() != 0
        for pid in sleep_pids:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_task_limits_cpu_memory_processes_and_workspace(tmp_path: Path) -> None:
    import shlex

    source = tmp_path / "source"
    source.mkdir()
    requests = []
    # The CPU assertion observes CFS throttling under load, not merely cpu.max.
    cpu = """import multiprocessing, pathlib, time
p=pathlib.Path('/sys/fs/cgroup/cpu.stat')
def throttled(): return int(dict(line.split() for line in p.read_text().splitlines())['nr_throttled'])
def busy():
    end=time.monotonic()+2
    while time.monotonic()<end: pass
before=throttled()
children=[multiprocessing.Process(target=busy) for _ in range(3)]
for c in children: c.start()
for c in children: c.join()
print('throttled=',throttled()>before)
"""
    pids = """import os, signal, time
children=[]
try:
    for i in range(200):
        try: p=os.fork()
        except BlockingIOError:
            print('pids_limited=True', flush=True); break
        if p==0:
            time.sleep(30); os._exit(0)
        children.append(p)
finally:
    for p in children: os.kill(p, signal.SIGKILL)
    for p in children: os.waitpid(p, 0)
"""
    storage = """import errno
try:
    with open('too-large','wb') as f: f.write(b'x' * (12*1024*1024))
except OSError as e: print('storage_limited=',e.errno==errno.ENOSPC)
"""
    memory = "x=bytearray(256*1024*1024); print('memory_not_limited')"
    command = "; ".join(
        [
            f"python -c {shlex.quote(cpu)}",
            f"python -c {shlex.quote(pids)}",
            f"python -c {shlex.quote(storage)}",
            "rm -f too-large",
            f"python -c {shlex.quote(memory)}",
            "echo memory_status=$?",
        ]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=(
                sse(
                    tool_chunk(
                        call(0, json.dumps({"command": command}), call_id="limits", name="bash"), finish="tool_calls"
                    )
                )
                if len(requests) == 1
                else sse(chunk("done", finish="stop"))
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Run quota probes",
                api_key="limit-test-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                cpus=0.5,
                memory_bytes=128 * 1024**2,
                pids=24,
                workspace_bytes=8 * 1024**2,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "storage" in result.error
    output = requests[1]["messages"][-1]["content"]
    assert "throttled= True" in output
    assert "pids_limited=True" in output
    assert "storage_limited= True" in output
    assert "memory_not_limited" not in output
    assert "memory_status=137" in output


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_task_reports_output_limit_instead_of_buffering_without_bound(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(
            200,
            content=(
                sse(
                    tool_chunk(
                        call(
                            0, json.dumps({"command": "python -c 'print(\"x\"*200000)'"}), call_id="output", name="bash"
                        ),
                        finish="tool_calls",
                    )
                )
                if len(requests) == 1
                else sse(chunk("done", finish="stop"))
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Produce output",
                api_key="output-test-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                output_bytes=65536,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "output limit exceeded" in result.error


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_cleanup_failure_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import shutil

    real_docker = shutil.which("docker")
    assert real_docker
    source = tmp_path / "source"
    source.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "docker"
    fake.write_text(
        '#!/bin/sh\ncase "$1" in rm|inspect) echo simulated-daemon-failure >&2; exit 1;; esac\n'
        f'exec {real_docker} "$@"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=sse(chunk("done", finish="stop"))))
    task = None
    try:
        async with httpx.AsyncClient(transport=transport) as client:
            task = await start_task(
                TaskConfig(
                    repository=source,
                    storage_dir=tmp_path / "tasks",
                    image=os.environ["TASK_DOCKER_IMAGE"],
                    goal="Finish",
                    api_key="cleanup-test-secret",
                    base_url="https://example.invalid/v1",
                    model_id="test",
                    context_window=4096,
                    max_tokens=128,
                    http_client=client,
                )
            )
            result = await task.result()
        assert result.reason == "cleanup_error"
        assert result.error and "cleanup" in result.error
    finally:
        if task:
            process = await asyncio.create_subprocess_exec(
                real_docker,
                "rm",
                "-f",
                "aster-task-" + task.task_id,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await process.wait()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_storage_exhaustion_is_a_task_failure(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = (
            sse(
                tool_chunk(
                    call(
                        0,
                        json.dumps({"command": "dd if=/dev/zero of=large bs=1048576 count=3"}),
                        call_id="fill",
                        name="bash",
                    ),
                    finish="tool_calls",
                )
            )
            if len(requests) == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Fill storage",
                api_key="quota-test-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                workspace_bytes=1024**2,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "space" in result.error.lower()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_file_tool_storage_failure_is_not_hidden_by_model_success(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(
                tool_chunk(
                    call(0, json.dumps({"path": "big", "content": "x" * (1200 * 1024)}), call_id="fill", name="write"),
                    finish="tool_calls",
                )
            )
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Write a large file",
                api_key="write-quota-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                workspace_bytes=1024**2,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "space" in result.error.lower()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_suppressed_workspace_exhaustion_is_reported(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(
                tool_chunk(
                    call(
                        0,
                        json.dumps({"command": "dd if=/dev/zero of=large bs=1048576 count=3 2>/dev/null"}),
                        call_id="fill",
                        name="bash",
                    ),
                    finish="tool_calls",
                )
            )
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Fill storage",
                api_key="suppressed-quota-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                workspace_bytes=1024**2,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "storage" in result.error.lower()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_recovered_hidden_storage_exhaustion_is_reported(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        command = "dd if=/dev/zero of=large bs=1048576 count=3 2>/dev/null; rm -f large; true"
        body = (
            sse(tool_chunk(call(0, json.dumps({"command": command}), call_id="fill", name="bash"), finish="tool_calls"))
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Fill storage",
                api_key="recovered-quota-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                workspace_bytes=1024**2,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "storage" in result.error.lower()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_failed_syscall_monitor_does_not_report_success(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            200,
            content=(
                sse(
                    tool_chunk(
                        call(0, json.dumps({"command": 'kill -9 "$PPID"'}), call_id="kill-monitor", name="bash"),
                        finish="tool_calls",
                    )
                )
                if calls == 1
                else sse(chunk("done", finish="stop"))
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Kill the monitor",
                api_key="monitor-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "monitor" in result.error


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_hidden_mmap_storage_exhaustion_is_reported(tmp_path: Path) -> None:
    import shlex

    source = tmp_path / "source"
    source.mkdir()
    calls = 0
    script = (
        'import mmap; f=open("x","w+b"); f.truncate(3*1024*1024); m=mmap.mmap(f.fileno(),0); m[:]=b"x"*(3*1024*1024)'
    )
    command = f"python -c {shlex.quote(script)} 2>/dev/null; rm -f x; true"

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(tool_chunk(call(0, json.dumps({"command": command}), call_id="fill", name="bash"), finish="tool_calls"))
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Fill storage",
                api_key="mmap-quota-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                workspace_bytes=1024**2,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "storage" in result.error.lower()


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_background_commands_do_not_hold_a_completed_shell_open(tmp_path: Path) -> None:
    import asyncio

    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(
                tool_chunk(
                    call(0, json.dumps({"command": "sleep 60 >/dev/null 2>&1 &"}), call_id="background", name="bash"),
                    finish="tool_calls",
                )
            )
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Start a background command",
                api_key="background-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                command_timeout=4,
            )
        )
        result = await asyncio.wait_for(task.result(), 10)
    assert result.reason == "completed", result.error


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_shell_trap_signal_is_not_swallowed(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            body = sse(
                tool_chunk(
                    call(0, json.dumps({"command": "kill -TRAP $$; touch resumed"}), call_id="trap", name="bash"),
                    finish="tool_calls",
                )
            )
        elif len(requests) == 2:
            body = sse(
                tool_chunk(call(0, json.dumps({"path": "resumed"}), call_id="check", name="read"), finish="tool_calls")
            )
        else:
            body = sse(chunk("done", finish="stop"))
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Test signals",
                api_key="signals-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "completed", result.error
    assert len(requests) == 3
    assert "No such file" in requests[2]["messages"][-1]["content"]


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_shell_stop_signal_is_not_swallowed(tmp_path: Path) -> None:
    import asyncio

    source = tmp_path / "source"
    source.mkdir()
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(
                tool_chunk(
                    call(0, json.dumps({"command": "kill -STOP $$; touch resumed"}), call_id="stop", name="bash"),
                    finish="tool_calls",
                )
            )
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Test signals",
                api_key="stop-signal-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                command_timeout=2,
            )
        )
        result = await asyncio.wait_for(task.result(), 10)
    assert result.reason == "failed"
    assert result.error and "timeout" in result.error


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_shell_resumes_after_sigcont(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        command = "(sleep 0.2; kill -CONT $$) & kill -STOP $$; echo resumed"
        body = (
            sse(
                tool_chunk(
                    call(0, json.dumps({"command": command}), call_id="continue", name="bash"), finish="tool_calls"
                )
            )
            if len(requests) == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Test signals",
                api_key="continue-signal-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                command_timeout=3,
            )
        )
        result = await task.result()
    assert result.reason == "completed", result.error
    assert "resumed" in requests[1]["messages"][-1]["content"]


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_shell_high_exit_status_is_returned_to_model(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        body = (
            sse(
                tool_chunk(
                    call(0, json.dumps({"command": "exit 200"}), call_id="status", name="bash"), finish="tool_calls"
                )
            )
            if len(requests) == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Test exit code",
                api_key="exit-status-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            )
        )
        result = await task.result()
    assert result.reason == "completed", result.error
    assert "Exit code: 200" in requests[1]["messages"][-1]["content"]


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
@pytest.mark.parametrize("kind", ["memory", "processes"])
async def test_suppressed_memory_and_process_exhaustion_are_reported(tmp_path: Path, kind: str) -> None:
    import shlex

    source = tmp_path / "source"
    source.mkdir()
    calls = 0
    if kind == "memory":
        script = "x=bytearray(256*1024*1024)"
    else:
        script = """import os,signal,time
children=[]
try:
 for i in range(100):
  try: p=os.fork()
  except BlockingIOError: break
  if p==0: time.sleep(30); os._exit(0)
  children.append(p)
finally:
 for p in children: os.kill(p,signal.SIGKILL)
 for p in children: os.waitpid(p,0)
"""
    command = f"python -c {shlex.quote(script)} >/dev/null 2>&1; true"

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = (
            sse(
                tool_chunk(call(0, json.dumps({"command": command}), call_id="quota", name="bash"), finish="tool_calls")
            )
            if calls == 1
            else sse(chunk("done", finish="stop"))
        )
        return httpx.Response(200, content=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        task = await start_task(
            TaskConfig(
                repository=source,
                storage_dir=tmp_path / "tasks",
                image=os.environ["TASK_DOCKER_IMAGE"],
                goal="Exhaust quota",
                api_key="memory-pids-secret",
                base_url="https://example.invalid/v1",
                model_id="test",
                context_window=4096,
                max_tokens=128,
                http_client=client,
                memory_bytes=128 * 1024**2,
                pids=24,
            )
        )
        result = await task.result()
    assert result.reason == "failed"
    assert result.error and "memory or process limit" in result.error


@pytest.mark.skipif(
    not os.environ.get("TASK_DOCKER_IMAGE"), reason="Set TASK_DOCKER_IMAGE to run real Docker acceptance"
)
async def test_start_failure_cleans_up_created_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import shutil

    real_docker = shutil.which("docker")
    assert real_docker
    source = tmp_path / "source"
    source.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "docker"
    fake.write_text(
        f'#!/bin/sh\ncase "$1" in start) echo simulated-start-failure >&2; exit 1;; esac\nexec {real_docker} "$@"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    task = await start_task(
        TaskConfig(
            repository=source,
            storage_dir=tmp_path / "tasks",
            image=os.environ["TASK_DOCKER_IMAGE"],
            goal="Start a task",
            api_key="startup-failure-secret",
            base_url="https://example.invalid/v1",
            model_id="test",
            context_window=4096,
            max_tokens=128,
        )
    )
    try:
        result = await task.result()
        assert result.reason == "failed"
        assert result.error and "simulated-start-failure" in result.error
        process = await asyncio.create_subprocess_exec(
            real_docker,
            "inspect",
            "aster-task-" + task.task_id,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert await process.wait() != 0
    finally:
        cleanup = await asyncio.create_subprocess_exec(
            real_docker,
            "rm",
            "-f",
            "aster-task-" + task.task_id,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await cleanup.wait()
