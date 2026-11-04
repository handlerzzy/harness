"""Configuration and event display shared by the runnable examples."""

from __future__ import annotations

import os
import sys
from typing import Any

MODEL_VARIABLES = ("MODEL_API_KEY", "MODEL_BASE_URL", "MODEL_ID", "MODEL_CONTEXT_WINDOW", "MODEL_MAX_TOKENS")


def model_options() -> dict[str, Any]:
    missing = [name for name in MODEL_VARIABLES if not os.environ.get(name)]
    if missing:
        raise ValueError(f"Missing environment variables: {', '.join(missing)}. See README.md.")
    try:
        context_window = int(os.environ["MODEL_CONTEXT_WINDOW"])
        max_tokens = int(os.environ["MODEL_MAX_TOKENS"])
        if max_tokens <= 0 or context_window <= max_tokens:
            raise ValueError
    except ValueError:
        raise ValueError(
            "Model limits must be positive integers, with MODEL_CONTEXT_WINDOW > MODEL_MAX_TOKENS."
        ) from None
    return {
        "api_key": os.environ["MODEL_API_KEY"],
        "base_url": os.environ["MODEL_BASE_URL"],
        "model_id": os.environ["MODEL_ID"],
        "context_window": context_window,
        "max_tokens": max_tokens,
    }


def display_event(event: dict[str, Any]) -> None:
    if event["type"] == "message_update":
        update = event["assistantMessageEvent"]
        if update["type"] == "text_delta":
            print(update["delta"], end="", flush=True)
    elif event["type"] == "tool_execution_start":
        print(f"\n[tool] {event['toolName']}", file=sys.stderr)
