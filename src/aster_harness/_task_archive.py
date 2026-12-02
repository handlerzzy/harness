"""Safely extract task content without making directory modes depend on umask."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path


def extract_task_archive(archive: tarfile.TarFile, destination: Path) -> None:
    # The data filter remains responsible for traversal, links and special files.
    # It deliberately clears directory modes. Restore their ordinary permission
    # bits after extraction, deepest first, without following symbolic links.
    archive.extractall(destination, filter="data")
    root = destination.resolve()
    directories: dict[Path, int] = {}
    for member in archive.getmembers():
        if not member.isdir():
            continue
        filtered = tarfile.data_filter(member, str(destination))
        if filtered is None:
            continue
        path = destination / filtered.name
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError("archive directory is not a contained directory")
        directories[path] = member.mode & 0o777
    for path, mode in sorted(directories.items(), key=lambda item: len(item[0].parts), reverse=True):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
