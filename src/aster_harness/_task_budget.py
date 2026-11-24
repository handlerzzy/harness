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
        self.inflight_attempts = 0
        self.inflight_tokens = 0

    def reserve(self, payload: dict[str, Any]) -> tuple[int, int]:
        if self.stopped:
            raise BudgetExhausted("task stopped")
        # UTF-8 bytes are a conservative, reproducible proxy; this is not billing.
        input_tokens = len(
            json.dumps({k: v for k, v in payload.items() if k != "max_completion_tokens"}, ensure_ascii=False).encode()
        )
        available = self.max_tokens - self.charged
        context_estimate = (input_tokens + 3) // 4
        output = min(int(payload["max_completion_tokens"]), available - input_tokens, self.context - context_estimate)
        if self.attempts >= self.max_attempts or output < 1:
            self.on_stop()
            raise BudgetExhausted("task model budget exhausted")
        payload["max_completion_tokens"] = output
        self.attempts += 1
        self.charged += input_tokens + output
        self.inflight_attempts += 1
        self.inflight_tokens += input_tokens + output
        self.on_update()
        return input_tokens, output

    def settle(self, reservation: tuple[int, int], usage: dict[str, Any] | None) -> None:
        estimated_input, reserved_output = reservation
        self.charged -= estimated_input + reserved_output
        self.inflight_attempts -= 1
        self.inflight_tokens -= estimated_input + reserved_output
        raw_input = usage.get("input") if usage else None
        raw_output = usage.get("output") if usage else None
        cached = usage.get("cacheRead", 0) if usage else 0
        input_known = type(raw_input) is int and raw_input >= 0 and type(cached) is int and cached >= 0
        output_known = type(raw_output) is int and raw_output >= 0
        if input_known and isinstance(raw_input, int) and isinstance(cached, int):
            self.known_input += raw_input + cached
            self.charged += raw_input + cached
        else:
            self.estimated_tokens += estimated_input
            self.charged += estimated_input
        if output_known and isinstance(raw_output, int):
            self.known_output += raw_output
            self.charged += raw_output
        else:
            self.estimated_tokens += reserved_output
            self.charged += reserved_output
        if not input_known or not output_known:
            self.unknown_attempts += 1
        self.on_update()

    def snapshot(self) -> dict[str, int]:
        return {
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "token_limit": self.max_tokens,
            "charged_tokens": self.charged,
            "known_input_tokens": self.known_input,
            "known_output_tokens": self.known_output,
            "estimated_tokens": self.estimated_tokens + self.inflight_tokens,
            "unknown_attempts": self.unknown_attempts + self.inflight_attempts,
            "inflight_attempts": self.inflight_attempts,
        }
