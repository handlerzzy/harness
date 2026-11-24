"""Task-wide accounting at the model HTTP dispatch boundary."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any


class BudgetExhausted(RuntimeError):
    pass


class TaskBudget:
    def __init__(
        self, attempts: int, tokens: int, context: int, on_stop: Callable[[], None], on_update: Callable[[], None]
    ) -> None:
        self.max_attempts = attempts
        self.max_tokens = tokens
        self.context = context
        self.on_stop = on_stop
        self.on_update = on_update
        self.stopped = False
        self.attempts = 0
        self.charged = 0
        self.known_input = 0
        self.known_output = 0
        self.estimated_tokens = 0
        self.unknown_attempts = 0

    def reserve(self, payload: dict[str, Any]) -> tuple[int, int]:
        if self.stopped:
            raise BudgetExhausted("task stopped")
        # UTF-8 bytes are a conservative, reproducible proxy; this is not billing.
        input_tokens = len(
            json.dumps({k: v for k, v in payload.items() if k != "max_completion_tokens"}, ensure_ascii=False).encode()
        )
        available = self.max_tokens - self.charged
        output = min(int(payload["max_completion_tokens"]), available - input_tokens, self.context - input_tokens)
        if self.attempts >= self.max_attempts or output < 1:
            self.on_stop()
            raise BudgetExhausted("task model budget exhausted")
        payload["max_completion_tokens"] = output
        self.attempts += 1
        self.charged += input_tokens + output
        self.on_update()
        return input_tokens, output

    def settle(self, reservation: tuple[int, int], usage: dict[str, Any] | None) -> None:
        estimated_input, reserved_output = reservation
        self.charged -= estimated_input + reserved_output
        if usage is not None and all(type(usage.get(k)) is int and usage[k] >= 0 for k in ("input", "output")):
            input_tokens = usage["input"] + usage.get("cacheRead", 0)
            output_tokens = usage["output"]
            self.known_input += input_tokens
            self.known_output += output_tokens
            self.charged += input_tokens + output_tokens
        else:
            self.unknown_attempts += 1
            self.estimated_tokens += estimated_input + reserved_output
            self.charged += estimated_input + reserved_output
        self.on_update()

    def snapshot(self) -> dict[str, int]:
        return {
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "token_limit": self.max_tokens,
            "charged_tokens": self.charged,
            "known_input_tokens": self.known_input,
            "known_output_tokens": self.known_output,
            "estimated_tokens": self.estimated_tokens,
            "unknown_attempts": self.unknown_attempts,
        }
