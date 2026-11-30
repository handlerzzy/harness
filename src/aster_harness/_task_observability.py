"""Bounded, opt-in Langfuse OTLP export for public repository-task events."""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx


@dataclass(frozen=True)
class LangfuseConfig:
    base_url: str
    public_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    include_raw_content: bool = False
    queue_size: int = 128
    timeout: float = 2.0
    flush_timeout: float = 3.0
    http_client: httpx.AsyncClient | None = field(default=None, repr=False, compare=False)

    def validate(self) -> None:
        url = urlsplit(self.base_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Langfuse base URL must be an HTTP(S) URL without credentials, query, or fragment")
        if not self.public_key or not self.secret_key:
            raise ValueError("Langfuse public and secret keys are required")
        if type(self.queue_size) is not int or not 1 <= self.queue_size <= 1024:
            raise ValueError("Langfuse queue size must be between 1 and 1024")
        if any(not math.isfinite(x) or not 0 < x <= 10 for x in (self.timeout, self.flush_timeout)):
            raise ValueError("Langfuse timeouts must be between zero and ten seconds")


# These are event names emitted by this project, not names supplied by a model.
_EVENTS = frozenset(
    "task_start task_end task_execution_end task_stop_requested resources_released resources_release_unconfirmed agent_start agent_end turn_start turn_end message_start message_end tool_execution_start tool_execution_end budget_update approval_waiting approval_decision approval_requested child_started child_start_failed child_completed child_waiting child_message_accepted child_notification child_agent_start child_agent_end child_turn_start child_turn_end child_message_start child_message_end child_tool_execution_start child_tool_execution_end".split()
)
_REASONS = frozenset(
    "completed cancelled failed cleanup_error deadline budget_exhausted error stop aborted timeout denied approved expired unavailable toolUse length content_filter".split()
)
_SENSITIVE_KEYS = ("secret", "password", "credential", "api_key", "apikey", "authorization", "token")


def _clean(value: Any, secrets: tuple[str, ...], depth: int = 0, budget: list[int] | None = None) -> Any:
    """Bound traversal and scrub configured credentials even from object keys."""
    if budget is None:
        budget = [256]
    budget[0] -= 1
    if depth > 8 or budget[0] < 0:
        return "[omitted]"
    if isinstance(value, str):
        if len(value) > 4096:
            return "[omitted]"
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[redacted]")
        return value[:4096]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for k, v in itertools.islice(value.items(), 50):
            key = str(k)
            clean_key = str(_clean(key, secrets, depth + 1, budget))[:100]
            result[clean_key] = (
                "[redacted]"
                if any(x in key.lower() for x in _SENSITIVE_KEYS) or key.lower().startswith(("error", "exception"))
                else _clean(v, secrets, depth + 1, budget)
            )
            if budget[0] < 0:
                break
        return result
    if isinstance(value, (list, tuple)):
        result_list = []
        for item in value[:50]:
            result_list.append(_clean(item, secrets, depth + 1, budget))
            if budget[0] < 0:
                break
        return result_list
    if value is None or type(value) in (bool, int, float):
        return value
    return "[omitted]"


class LangfuseExporter:
    def __init__(self, config: LangfuseConfig, task_id: str, model_secret: str) -> None:
        self.config = config
        self.task_id = task_id
        self.secrets = (model_secret, config.public_key, config.secret_key)
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=config.queue_size)
        self.sent = 0
        self.root_sent = False
        self.events_enqueued = 0
        self.failed = 0
        self.dropped = 0
        self.start_ns = time.time_ns()
        self.root_span = uuid.uuid4().hex[:16]
        self.starts: dict[tuple[str, str, str], int] = {}
        self.agent_spans: dict[str, str] = {}
        self.closed = False
        self.inflight = False
        self.worker = asyncio.create_task(self._worker())

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "sent": self.sent,
            "root_sent": self.root_sent,
            "failed": self.failed,
            "dropped": self.dropped,
            "pending": self.queue.qsize() + int(self.inflight and not self.closed),
        }

    def emit(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if not isinstance(kind, str) or kind not in _EVENTS:
            return
        now = time.time_ns()
        child_event = event.get("child_event")
        inner: dict[str, Any] = child_event if isinstance(child_event, dict) else event
        meta: dict[str, Any] = {}
        for key in ("task_id", "agent_id", "parent_agent_id", "run_id"):
            value = event.get(key)
            if isinstance(value, str) and len(value) == 32 and all(c in "0123456789abcdef" for c in value):
                meta[key] = value
        call_id = event.get("tool_call_id")
        if isinstance(call_id, str) and len(call_id) <= 4096:
            # Model-supplied IDs may themselves contain private text. A digest preserves correlation.
            meta["tool_call_id_sha256"] = hashlib.sha256(call_id.encode()).hexdigest()
        reason = event.get("reason")
        if isinstance(reason, str) and reason in _REASONS:
            meta["reason"] = reason
        if type(inner.get("isError")) is bool:
            meta["is_error"] = inner["isError"]
        approval_wait = event.get("approval_wait_seconds")
        if (
            isinstance(approval_wait, (int, float))
            and not isinstance(approval_wait, bool)
            and math.isfinite(approval_wait)
            and approval_wait >= 0
        ):
            meta["approval_wait_seconds"] = approval_wait
        budget = event.get("budget")
        if isinstance(budget, dict):
            for key in (
                "attempts",
                "max_attempts",
                "token_limit",
                "charged_tokens",
                "known_input_tokens",
                "known_output_tokens",
                "estimated_tokens",
                "unknown_attempts",
                "inflight_attempts",
                "cache_read_tokens",
                "cache_miss_tokens",
                "cache_usage_attempts",
            ):
                value = budget.get(key)
                if type(value) is int and 0 <= value < 2**63:
                    meta["budget_" + key] = value
        # Restrict tool names to built-in names, not arbitrary free text.
        tool = event.get("toolName")
        if isinstance(tool, str) and tool in {
            "read",
            "write",
            "edit",
            "bash",
            "read_snapshot",
            "read_evidence",
            "send_parent",
            "send_child",
            "delegate",
            "wait_child",
            "verify_evidence",
        }:
            meta["tool_name"] = tool
        message_value = inner.get("message")
        message: dict[str, Any] = message_value if isinstance(message_value, dict) else {}
        for timing in ("durationMs", "timeToFirstTokenMs"):
            value = message.get(timing)
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(value)
                and 0 <= value < 2**63
            ):
                meta[timing] = value
        role_value = message.get("role")
        role = role_value if isinstance(role_value, str) else ""
        model_stop = message.get("stopReason")
        if isinstance(model_stop, str) and model_stop in _REASONS:
            meta["model_stop_reason"] = model_stop
        start_key = (
            str(meta.get("agent_id", "")),
            str(meta.get("tool_call_id_sha256", "")),
            str(kind).removesuffix("_start").removesuffix("_end") + (":" + role if "message_" in kind else ""),
        )
        if str(kind).endswith("_start") and len(self.starts) < 1024:
            self.starts[start_key] = now
        begin = self.starts.pop(start_key, now) if str(kind).endswith("_end") else now
        attrs = [
            {"key": "langfuse.observation.metadata." + k, "value": {"stringValue": str(v)}} for k, v in meta.items()
        ]
        observation_type = "event"
        agent_id = meta.get("agent_id")
        if agent_id and kind in {"agent_start", "child_agent_start"} and len(self.agent_spans) < 1024:
            self.agent_spans[agent_id] = uuid.uuid4().hex[:16]
        agent_span = self.agent_spans.get(agent_id, self.root_span) if agent_id else self.root_span
        parent_span = agent_span
        span_id = uuid.uuid4().hex[:16]
        if kind in {"agent_end", "child_agent_end"} and agent_id:
            observation_type = "agent"
            span_id = self.agent_spans.get(agent_id, uuid.uuid4().hex[:16])
            parent_id = meta.get("parent_agent_id")
            parent_span = self.agent_spans.get(parent_id, self.root_span) if parent_id else self.root_span
            self.agent_spans.pop(agent_id, None)
        elif kind in {"tool_execution_end", "child_tool_execution_end"}:
            observation_type = "tool"
        elif kind in {"message_end", "child_message_end"} and role == "assistant":
            observation_type = "generation"
            usage = message.get("usage")
            if isinstance(usage, dict):
                counts = {
                    k: usage[k]
                    for k in ("input", "output", "cacheRead", "cacheWrite", "totalTokens")
                    if type(usage.get(k)) is int and 0 <= usage[k] < 2**63
                }
                if counts:
                    attrs.append(
                        {"key": "langfuse.observation.usage_details", "value": {"stringValue": json.dumps(counts)}}
                    )
        attrs.append({"key": "langfuse.observation.type", "value": {"stringValue": observation_type}})
        if self.config.include_raw_content:
            raw = json.dumps(_clean(event, self.secrets), ensure_ascii=True, default=str)
            # Drop oversized raw payloads rather than truncate JSON or allow unbounded queued bytes.
            if len(raw.encode()) <= 16384:
                attrs.append({"key": "langfuse.observation.input", "value": {"stringValue": raw}})
        span = {
            "traceId": self.task_id,
            "spanId": span_id,
            "parentSpanId": parent_span,
            "name": kind,
            "startTimeUnixNano": str(begin),
            "endTimeUnixNano": str(now),
            "attributes": attrs,
        }
        if self._enqueue(span):
            self.events_enqueued += 1

    def _enqueue(self, span: dict[str, Any]) -> bool:
        try:
            self.queue.put_nowait(span)
            return True
        except asyncio.QueueFull:
            self.dropped += 1
            return False

    async def _worker(self) -> None:
        client = self.config.http_client or httpx.AsyncClient()
        try:
            while True:
                span = await self.queue.get()
                self.inflight = True
                try:
                    body = {"resourceSpans": [{"scopeSpans": [{"scope": {"name": "aster-harness"}, "spans": [span]}]}]}
                    async with asyncio.timeout(self.config.timeout):
                        response = await client.post(
                            self.config.base_url.rstrip("/") + "/api/public/otel/v1/traces",
                            json=body,
                            auth=(self.config.public_key, self.config.secret_key),
                            headers={"x-langfuse-ingestion-version": "4"},
                            follow_redirects=False,
                        )
                    response.raise_for_status()
                    result = response.json() if response.content else {}
                    rejected = (
                        result.get("partialSuccess", {}).get("rejectedSpans", 0) if isinstance(result, dict) else 0
                    )
                    if self.closed:
                        return
                    if int(rejected or 0):
                        self.failed += 1
                    elif span["spanId"] == self.root_span:
                        self.root_sent = True
                    else:
                        self.sent += 1
                except asyncio.CancelledError:
                    if not self.closed:
                        self.dropped += 1
                    raise
                except Exception:
                    if not self.closed:
                        self.failed += 1
                finally:
                    self.inflight = False
                    self.queue.task_done()
        finally:
            if self.config.http_client is None:
                await client.aclose()

    async def close(self) -> dict[str, Any]:
        now = time.time_ns()
        if self.events_enqueued:
            self._enqueue(
                {
                    "traceId": self.task_id,
                    "spanId": self.root_span,
                    "name": "repository_task",
                    "startTimeUnixNano": str(self.start_ns),
                    "endTimeUnixNano": str(now),
                    "attributes": [{"key": "langfuse.observation.type", "value": {"stringValue": "span"}}],
                }
            )
        try:
            await asyncio.wait_for(self.queue.join(), timeout=self.config.flush_timeout)
        except TimeoutError:
            pass
        self.closed = True
        if self.inflight:
            self.dropped += 1
        self.worker.cancel()
        done, _ = await asyncio.wait({self.worker}, timeout=0.1)
        if done:
            await asyncio.gather(*done, return_exceptions=True)
        while not self.queue.empty():
            self.queue.get_nowait()
            self.queue.task_done()
            self.dropped += 1
        return self.status()
