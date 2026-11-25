"""Apply a patch to a clean copy and execute host-supplied rules in Docker."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_STATIC_CHECK = """\
import ast, json, os, pathlib, sys
rules = json.loads(sys.argv[1])
root = pathlib.Path('/work').resolve()
try:
    allowed = set(rules['python_ast'])
    found = set()
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in dirs:
            if (pathlib.Path(directory) / name).is_symlink():
                sys.exit(1)
        for name in files:
            path = pathlib.Path(directory) / name
            if path.is_symlink() or not path.is_file():
                sys.exit(1)
            found.add(path.relative_to(root).as_posix())
    if found != allowed:
        sys.exit(1)
    for name, expected in rules['python_ast'].items():
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 1048576:
            sys.exit(1)
        actual = ast.parse(path.read_text(encoding='utf-8'))
        reference = ast.parse(expected)
        if ast.dump(actual, include_attributes=False) != ast.dump(reference, include_attributes=False):
            sys.exit(1)
except (OSError, ValueError, SyntaxError, RecursionError, UnicodeError):
    sys.exit(1)
"""


@dataclass(frozen=True)
class Acceptance:
    status: Literal["passed", "failed", "not_run"]
    reason: str


def accept_patch(baseline: Path, patch: Path | None, rule: str, image: str, *, timeout: float = 60) -> Acceptance:
    """Apply a patch and compare source ASTs to a host-supplied JSON rule.

    Only declarative ``python_ast`` rules are supported. Repository code is
    parsed as data, never imported or executed by the checking process.
    """
    if patch is None or not patch.is_file() or patch.stat().st_size == 0:
        return Acceptance("not_run", "patch_unavailable")
    if not image.startswith("sha256:") or len(image) != 71 or any(c not in "0123456789abcdef" for c in image[7:]):
        raise ValueError("image must be a fixed sha256 image ID")
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    with tempfile.TemporaryDirectory(prefix="aster-accept-") as temporary:
        root = Path(temporary)
        workspace = root / "workspace"
        shutil.copytree(baseline, workspace, symlinks=True, ignore=shutil.ignore_patterns(".git"))
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        try:
            applied = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "apply", "--binary", "--", str(patch.resolve())],
                cwd=workspace,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired):
            return Acceptance("not_run", "patch_application_unavailable")
        if applied.returncode:
            return Acceptance("failed", "patch_not_applicable")
        try:
            parsed = json.loads(rule)
            files = parsed["python_ast"]
            if (
                set(parsed) != {"python_ast"}
                or not isinstance(files, dict)
                or not files
                or len(rule.encode()) > 65536
                or any(
                    not isinstance(name, str)
                    or not name
                    or "\x00" in name
                    or name.startswith("/")
                    or any(part in {"", ".", ".."} for part in name.split("/"))
                    or not isinstance(source, str)
                    for name, source in files.items()
                )
            ):
                raise ValueError("invalid rule")
        except (ValueError, TypeError, KeyError):
            return Acceptance("not_run", "unsupported_acceptance_rule")
        container = "aster-accept-" + uuid.uuid4().hex
        try:
            result = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--name",
                    container,
                    "--pull=never",
                    "--network=none",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--pids-limit=128",
                    "--cpus=2",
                    "--memory=2g",
                    "--mount",
                    f"type=bind,src={workspace},dst=/work,readonly",
                    "--workdir",
                    "/tmp",
                    "--entrypoint",
                    "python",
                    image,
                    "-I",
                    "-c",
                    _STATIC_CHECK,
                    rule,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            try:
                cleanup = subprocess.run(
                    ["docker", "rm", "-f", container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10
                )
            except (OSError, subprocess.TimeoutExpired):
                return Acceptance("not_run", "acceptance_timeout_cleanup_unconfirmed")
            return Acceptance(
                "not_run", "acceptance_timeout" if cleanup.returncode == 0 else "acceptance_timeout_cleanup_unconfirmed"
            )
        except OSError:
            return Acceptance("not_run", "acceptance_environment_unavailable")
        if result.returncode in (125, 126, 127):
            return Acceptance("not_run", "acceptance_environment_unavailable")
        return Acceptance(
            "passed" if result.returncode == 0 else "failed", "rule_passed" if result.returncode == 0 else "rule_failed"
        )
