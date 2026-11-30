"""Bounded initial repository instructions from the immutable task input."""

from __future__ import annotations

import hashlib
import io
import tarfile
from typing import Any


def repository_instructions(archive: bytes, limit: int) -> tuple[str, dict[str, Any]] | None:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as source:
        try:
            info = source.getmember("AGENTS.md")
        except KeyError:
            return None
        # Never resolve symlinks or hard links while assembling model context.
        if not info.isfile():
            return None
        stream = source.extractfile(info)
        assert stream is not None
        with stream:
            raw = stream.read(limit)
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return None
    details = {
        "path": "AGENTS.md",
        "source": "initial_repository_snapshot",
        "included_bytes": len(raw),
        "file_bytes": info.size,
        "truncated": info.size > len(raw),
        "included_sha256": hashlib.sha256(raw).hexdigest(),
    }
    message = (
        "Repository instructions from AGENTS.md at task start (project guidance within the host tool policy):\n\n"
        + text
    )
    if details["truncated"]:
        message += "\n\n[AGENTS.md truncated at the context budget. Read the remaining applicable instructions with the provided tools before changing files.]"
    return message, details
