"""Offline Harbor Docker backend with bounded, memory-backed writable storage."""

import asyncio
import io
import json
import shutil
import tarfile
import tempfile
import uuid
from pathlib import Path
from typing import Any

from harbor.environments.capabilities import EnvironmentCapabilities
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import NetworkMode, NetworkPolicy


class OfflineDockerEnvironment(DockerEnvironment):
    def __init__(self, *args: Any, repository: str = "/app", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self._keep_containers:
            raise ValueError("offline Docker cannot retain temporary bounded containers")
        if self.task_env_config.env or self._persistent_env or self._compose_task_env:
            raise ValueError("offline Docker does not accept task or agent environment variables")
        if repository not in {"/app", "/testbed"}:
            raise ValueError("repository must be /app or /testbed")
        self.repository = repository
        expected_mounts = {"/logs/agent", "/logs/verifier", "/logs/artifacts"}
        targets = [mount.get("target") for mount in self._mounts]
        if len(targets) != len(expected_mounts) or set(targets) != expected_mounts:
            raise ValueError("offline Docker does not accept additional mounts")
        self._mounts = []
        storage = self._effective_storage_mb
        if type(storage) is not int or storage < 2128 or not self._effective_memory_mb:
            raise ValueError("offline Docker requires explicit storage and memory limits")
        self.storage_limits = {
            repository: max(1024, storage // 5),
            "/logs": 16,
            "/root": 128,
            "/home": 128,
            "/var/tmp": 128,
            "/run": 64,
            "/dev": 64,
            "/dev/shm": 64,
        }
        self.storage_limits["/tmp"] = storage - sum(self.storage_limits.values())
        if self.storage_limits["/tmp"] < 512:
            raise ValueError("storage limit is too small for bounded workspaces")
        self._quota_dir = tempfile.TemporaryDirectory(prefix="aster-quota-compose-")
        self._quota_path = Path(self._quota_dir.name) / "quota.json"
        tmpfs = [
            f"{path}:size={size}m" + (",exec" if path in {repository, "/tmp"} else "")
            for path, size in self.storage_limits.items()
            if path not in {"/dev", "/dev/shm"}
        ]
        compose = {
            "services": {
                "main": {
                    "read_only": True,
                    "cap_drop": ["ALL"],
                    "shm_size": "64m",
                    "tmpfs": tmpfs,
                    "volumes": [f"/dev/null:{name}:ro" for name in ("/etc/hosts", "/etc/hostname", "/etc/resolv.conf")],
                }
            }
        }
        self._quota_path.write_text(json.dumps(compose))

    @staticmethod
    def _requires_egress_control(**kwargs: object) -> bool:
        return False

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(disable_internet=True, dynamic_network_policy=True, mounted=False)

    @property
    def _docker_compose_paths(self) -> list[Path]:
        if self._environment_docker_compose_path.exists() or self.extra_docker_compose_paths:
            raise ValueError("offline Docker supports only single-container tasks without compose overrides")
        return [*super()._docker_compose_paths, Path(__file__).with_name("offline-compose.yaml"), self._quota_path]

    async def start(self, force_build: bool) -> None:
        if force_build or not self.task_env_config.docker_image:
            raise ValueError("offline Docker requires a prebuilt task image")
        try:
            await super().start(force_build)
            target = await self._run_docker_compose_command(["ps", "-q", "main"])
            container_id = (target.stdout or "").strip()
            if not container_id:
                raise RuntimeError("cannot identify the task container")
            self._container_id = container_id
            await self._verify_storage()
            await self._seed_repository(container_id)
            result = await self.exec("mkdir -p /logs/agent /logs/verifier /logs/artifacts", timeout_sec=30)
            if result.return_code:
                raise RuntimeError("cannot prepare bounded log directories")
        except BaseException:
            await asyncio.shield(self.stop(delete=True))
            raise

    async def _verify_storage(self) -> None:
        inspect = await asyncio.create_subprocess_exec(
            "docker", "inspect", "--format", "{{json .Mounts}}", self._container_id,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        output, _ = await inspect.communicate()
        if inspect.returncode:
            raise RuntimeError("cannot inspect task container mounts")
        if any(mount.get("RW") is not False for mount in json.loads(output)):
            raise RuntimeError("unexpected writable mount in task container")
        mounts = await self.exec("cat /proc/mounts", timeout_sec=30)
        if mounts.return_code:
            raise RuntimeError("cannot inspect task filesystem mounts")
        entries = {parts[1]: parts for line in (mounts.stdout or "").splitlines() if len(parts := line.split()) >= 4}
        allowed_writable = set(self.storage_limits) | {
            "/proc", "/dev/pts", "/dev/mqueue", "/proc/interrupts", "/proc/kcore", "/proc/keys",
            "/proc/latency_stats", "/proc/timer_list",
        }
        for path, entry in entries.items():
            if "rw" in entry[3].split(",") and path not in allowed_writable:
                raise RuntimeError(f"unexpected writable mount: {path}")
        if "/" not in entries or "ro" not in entries["/"][3].split(","):
            raise RuntimeError("task root filesystem is not read-only")
        for path in ("/etc/hosts", "/etc/hostname", "/etc/resolv.conf"):
            if path not in entries or "ro" not in entries[path][3].split(","):
                raise RuntimeError(f"task mount is not read-only: {path}")
        for path, limit in self.storage_limits.items():
            if path not in entries or entries[path][2] != "tmpfs":
                raise RuntimeError(f"task mount is not tmpfs: {path}")
            result = await self.exec(f"stat -f -c '%S %b' {path}", timeout_sec=30)
            try:
                block_size, blocks = map(int, (result.stdout or "").split())
            except ValueError as exc:
                raise RuntimeError(f"cannot inspect task mount size: {path}") from exc
            if result.return_code or block_size * blocks > limit * 1024 * 1024:
                raise RuntimeError(f"task mount exceeds its size limit: {path}")

    async def _seed_repository(self, target: str) -> None:
        name = "aster-seed-" + uuid.uuid4().hex
        processes: list[asyncio.subprocess.Process] = []
        try:
            created = await asyncio.create_subprocess_exec(
                "docker", "create", "--name", name, "--network", "none", "--entrypoint", "/bin/true",
                self.task_env_config.docker_image, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            )
            processes.append(created)
            _, error = await created.communicate()
            if created.returncode:
                raise RuntimeError("cannot create repository seed: " + error.decode(errors="replace"))
            source = await asyncio.create_subprocess_exec(
                "docker", "cp", f"{name}:{self.repository}/.", "-",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            processes.append(source)
            extract = await asyncio.create_subprocess_exec(
                "docker", "exec", "-i", target, "tar", "--no-same-owner", "-xf", "-", "-C", self.repository,
                stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            processes.append(extract)
            assert source.stdout is not None and extract.stdin is not None
            while chunk := await source.stdout.read(1024 * 1024):
                extract.stdin.write(chunk)
                await extract.stdin.drain()
            extract.stdin.close()
            await extract.stdin.wait_closed()
            source_result, extract_result = await asyncio.gather(source.wait(), extract.wait())
            if source_result or extract_result:
                raise RuntimeError("cannot copy the task repository into bounded storage")
        finally:
            for process in processes:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
            if processes:
                await asyncio.gather(*(process.wait() for process in processes), return_exceptions=True)
            cleanup = await asyncio.create_subprocess_exec(
                "docker", "rm", "-f", name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
            )
            await cleanup.wait()

    async def stop(self, delete: bool) -> None:
        try:
            await super().stop(delete)
        finally:
            self._quota_dir.cleanup()

    async def _read_container(self, *command: str) -> bytes:
        process = await asyncio.create_subprocess_exec(
            "docker", "exec", self._container_id, *command,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            assert process.stdout is not None
            data = bytearray()
            while chunk := await process.stdout.read(1024 * 1024):
                data.extend(chunk)
                if len(data) > 64 * 1024 * 1024:
                    raise ValueError("container export exceeds 64 MiB")
            if await process.wait():
                raise RuntimeError("container export failed")
            return bytes(data)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()

    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        data = await self._read_container("cat", "--", source_path)
        await asyncio.to_thread(self._write_new_file, Path(target_path), data)

    @staticmethod
    def _write_new_file(target: Path, data: bytes) -> None:
        with target.open("xb") as stream:
            stream.write(data)

    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        data = await self._read_container("tar", "-C", source_dir, "-cf", "-", ".")
        await asyncio.to_thread(self._extract_export, data, Path(target_dir))

    @staticmethod
    def _extract_export(data: bytes, target: Path) -> None:
        with tempfile.TemporaryDirectory(prefix="aster-export-") as temporary:
            extracted = Path(temporary)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
                archive.extractall(extracted, filter="data")
            for item in extracted.rglob("*"):
                destination = target / item.relative_to(extracted)
                if destination.is_symlink() or (destination.exists() and not (item.is_dir() and destination.is_dir())):
                    raise ValueError("container export would overwrite a host artifact")
            shutil.copytree(extracted, target, dirs_exist_ok=True, symlinks=True)

    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        if network_policy.network_mode not in {NetworkMode.NO_NETWORK, NetworkMode.PUBLIC}:
            raise ValueError("offline Docker cannot use an allowlist")
        # PUBLIC here restores Harbor's baseline metadata; the container remains offline.
