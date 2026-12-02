"""Apply exactly one captured patch in a new Harbor task environment."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


class RegradeAgent(BaseAgent):
    def __init__(self, *args: object, patch_path: str, patch_sha256: str, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self.patch_path = Path(patch_path)
        self.patch_sha256 = patch_sha256

    @staticmethod
    def name() -> str:
        return "aster-regrade"

    def version(self) -> str:
        return "1.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        pass

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        patch = self.patch_path.read_bytes()
        if hashlib.sha256(patch).hexdigest() != self.patch_sha256:
            raise ValueError("captured patch digest changed before replay")
        if patch:
            await environment.upload_file(self.patch_path, "/tmp/aster-regrade.patch")
            result = await environment.exec(
                command=(
                    f"echo '{self.patch_sha256}  /tmp/aster-regrade.patch' | sha256sum -c - && "
                    "{ cd /app 2>/dev/null || cd /testbed; } && "
                    "git apply --binary /tmp/aster-regrade.patch"
                ),
                timeout_sec=300,
            )
            if result.return_code != 0:
                raise RuntimeError("captured patch could not be applied: " + ((result.stderr or "")[-4000:]))
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "replay.json").write_text(json.dumps({"patch_sha256": self.patch_sha256, "applied": True}))
