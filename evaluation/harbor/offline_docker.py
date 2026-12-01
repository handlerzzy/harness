"""Harbor Docker backend for a single container that remains offline throughout."""

from pathlib import Path

from harbor.environments.capabilities import EnvironmentCapabilities
from harbor.environments.docker.docker import DockerEnvironment
from harbor.models.task.config import NetworkMode, NetworkPolicy


class OfflineDockerEnvironment(DockerEnvironment):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        if self.task_env_config.env or self._persistent_env or self._compose_task_env:
            raise ValueError("offline Docker does not accept task or agent environment variables")

    @staticmethod
    def _requires_egress_control(**kwargs: object) -> bool:
        return False

    @property
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(
            disable_internet=True,
            dynamic_network_policy=True,
            mounted=True,
        )

    @property
    def _docker_compose_paths(self) -> list[Path]:
        if self._environment_docker_compose_path.exists() or self.extra_docker_compose_paths:
            raise ValueError("offline Docker supports only single-container tasks without compose overrides")
        return [*super()._docker_compose_paths, Path(__file__).with_name("offline-compose.yaml")]

    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        if network_policy.network_mode not in {NetworkMode.NO_NETWORK, NetworkMode.PUBLIC}:
            raise ValueError("offline Docker cannot use an allowlist")
        # PUBLIC here restores Harbor's baseline metadata; the container remains offline.
