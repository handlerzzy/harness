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
        self.cache_read_tokens = 0
        self.cache_miss_tokens = 0
        self.cache_usage_attempts = 0
        self._by_agent: dict[str, dict[str, int]] = {}
        self._by_retry: dict[str, dict[str, int]] = {}

    def _record(self, agent: str, retry: bool, before: dict[str, int]) -> None:
        after = self.snapshot()
        for groups, name in ((self._by_agent, agent), (self._by_retry, "retry" if retry else "initial")):
            bucket = groups.setdefault(name, {})
            for key, value in after.items():
                if key not in {"max_attempts", "token_limit"}:
                    bucket[key] = bucket.get(key, 0) + value - before[key]

    def breakdown(self) -> dict[str, dict[str, dict[str, int]]]:
        return {
            "by_agent": {agent: dict(values) for agent, values in self._by_agent.items()},
            "by_retry": {name: dict(values) for name, values in self._by_retry.items()},
        }

    def reserve(
        self, payload: dict[str, Any], *, agent: str = "unknown", retry: bool = False
    ) -> tuple[int, int, str, bool]:
        if self.stopped:
            raise BudgetExhausted("task stopped")
        # UTF-8 bytes are a conservative, reproducible proxy; this is not billing.
        output_key = "max_tokens" if "max_tokens" in payload else "max_completion_tokens"
        input_tokens = len(
            json.dumps({k: v for k, v in payload.items() if k != output_key}, ensure_ascii=False).encode()
        )
        available = self.max_tokens - self.charged
        context_estimate = (input_tokens + 3) // 4
        output = min(int(payload[output_key]), available - input_tokens, self.context - context_estimate)
        if self.attempts >= self.max_attempts or output < 1:
            self.on_stop()
            raise BudgetExhausted("task model budget exhausted")
        before = self.snapshot()
        payload[output_key] = output
        self.attempts += 1
        self.charged += input_tokens + output
        self.inflight_attempts += 1
        self.inflight_tokens += input_tokens + output
        self._record(agent, retry, before)
        self.on_update()
        return input_tokens, output, agent, retry

    def settle(self, reservation: tuple[int, int, str, bool], usage: dict[str, Any] | None) -> None:
        estimated_input, reserved_output, agent, retry = reservation
        before = self.snapshot()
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
            if usage is not None and "cacheRead" in usage:
                self.cache_read_tokens += cached
                self.cache_miss_tokens += raw_input
                self.cache_usage_attempts += 1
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
        self._record(agent, retry, before)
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
            "cache_read_tokens": self.cache_read_tokens,
            "cache_miss_tokens": self.cache_miss_tokens,
            "cache_usage_attempts": self.cache_usage_attempts,
        }


def cache_statistics(budget: dict[str, int]) -> dict[str, Any]:
    """Token-weighted cache ratio over reported usage; missing usage stays visible."""
    cached = budget.get("cache_read_tokens", 0)
    missed = budget.get("cache_miss_tokens", 0)
    measured = cached + missed
    attempts = budget.get("cache_usage_attempts", 0)
    return {
        "read_tokens": cached,
        "miss_tokens": missed,
        "hit_ratio": cached / measured if measured else None,
        "reported_attempts": attempts,
        "unreported_attempts": max(0, budget.get("attempts", 0) - attempts),
        "known_input_without_cache_usage": max(0, budget.get("known_input_tokens", 0) - measured),
    }
