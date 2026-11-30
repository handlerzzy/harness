"""DeepSeek Chat Completions capabilities, including explicitly selected gateways."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit


def is_deepseek(model: Mapping[str, Any]) -> bool:
    if str(model.get("provider", "")).lower() == "deepseek":
        return True
    host = (urlsplit(str(model.get("baseUrl", ""))).hostname or "").lower()
    return host == "deepseek.com" or host.endswith(".deepseek.com")


def thinking_options(level: str | None) -> dict[str, Any]:
    if level is None:
        return {}  # Direct Models callers can retain provider defaults.
    if level == "off":
        return {"thinking": {"type": "disabled"}}
    efforts = {"minimal": "low", "low": "low", "medium": "high", "high": "high", "xhigh": "high", "max": "max"}
    if level not in efforts:
        raise ValueError(f"Unsupported DeepSeek thinking level: {level}")
    return {"thinking": {"type": "enabled"}, "reasoning_effort": efforts[level]}
