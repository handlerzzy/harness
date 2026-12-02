from __future__ import annotations

import asyncio
import copy
import json
import math
import time
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

import httpx

from .._utils import get_field, maybe_await, now_ms
from ..event_stream import AssistantMessageEventStream
from ..types import Model
from ._deepseek import is_deepseek, thinking_options
from ._recovery import TRANSIENT_STATUSES, ProviderFailure, failure_info, provider_failure, retry_delay_ms


def _arguments(call: Mapping[str, Any]) -> str:
    raw = call.get("argumentsJson")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw, parse_constant=_reject_json_constant)
            if json.dumps(parsed, sort_keys=True, ensure_ascii=False) == json.dumps(
                call["arguments"], sort_keys=True, ensure_ascii=False
            ):
                return raw
        except (ValueError, TypeError):
            pass
    return json.dumps(call["arguments"], ensure_ascii=False)


def _text(content: Any, *, assistant: bool = False, separator: str = "") -> str:
    if isinstance(content, str):
        return content
    allowed = {"text", "thinking", "toolCall"} if assistant else {"text", "thinking"}
    if any(block.get("type") not in allowed for block in content):
        raise ValueError("Chat Completions currently supports only text history")
    return separator.join(block["text"] for block in content if block["type"] == "text")


def _payload(model: Model, context: Mapping[str, Any], options: Mapping[str, Any]) -> dict[str, Any]:
    deepseek = is_deepseek(model)
    messages: list[dict[str, Any]] = []
    pending_tool_ids: dict[str, None] = {}

    def append_missing_results() -> None:
        # A saved call may have outlived its execution (e.g. process exit).
        # Satisfy the HTTP protocol without inventing success or altering Session.
        messages.extend(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": "TOOL_OUTCOME_UNKNOWN: no recorded result; inspect actual state before repeating this action.",
            }
            for call_id in pending_tool_ids
        )
        pending_tool_ids.clear()

    if context.get("systemPrompt"):
        messages.append({"role": "system", "content": context["systemPrompt"]})
    for message in context.get("messages", []):
        if message["role"] != "toolResult":
            append_missing_results()
        if message["role"] == "assistant" and message.get("stopReason") in {"error", "aborted"}:
            continue
        if message["role"] == "toolResult":
            pending_tool_ids.pop(message["toolCallId"], None)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": message["toolCallId"],
                    "content": _text(message["content"], separator="\n"),
                }
            )
            continue
        if message["role"] not in {"user", "assistant"}:
            raise ValueError(f"Unsupported Chat Completions history role: {message['role']}")
        converted = {
            "role": message["role"],
            "content": _text(message["content"], assistant=message["role"] == "assistant"),
        }
        if message["role"] == "assistant":
            thinking = [
                block for block in message["content"] if isinstance(block, dict) and block.get("type") == "thinking"
            ]
            if thinking:
                converted["reasoning_content"] = "".join(block["thinking"] for block in thinking)
            elif deepseek and context.get("tools"):
                converted["reasoning_content"] = ""
            calls = [
                block for block in message["content"] if isinstance(block, dict) and block.get("type") == "toolCall"
            ]
            if calls:
                pending_tool_ids.update(dict.fromkeys(call["id"] for call in calls))
                converted["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": _arguments(call),
                        },
                    }
                    for call in calls
                ]
        messages.append(converted)
    append_missing_results()
    payload: dict[str, Any] = {
        "model": model["id"],
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens" if deepseek else "max_completion_tokens": options.get("maxTokens") or model["maxTokens"],
    }
    if deepseek:
        payload.update(thinking_options(options.get("reasoning")))
    if options.get("temperature") is not None:
        payload["temperature"] = options["temperature"]
    if context.get("tools"):
        tools = context["tools"]
        if deepseek:
            tools = sorted(tools, key=lambda tool: str(get_field(tool, "name")))
        payload["tools"] = [
            {
                "type": "function",
                "function": {key: get_field(tool, key) for key in ("name", "description", "parameters")},
            }
            for tool in tools
        ]
        if deepseek:
            # Schema property insertion order must not invalidate an unchanged catalog.
            payload["tools"] = json.loads(json.dumps(payload["tools"], ensure_ascii=False, sort_keys=True))
    if options.get("toolChoice") is not None:
        payload["tool_choice"] = options["toolChoice"]
    return payload


def _usage(raw: Mapping[str, Any]) -> dict[str, Any]:
    def count(value: Any) -> int | None:
        return value if type(value) is int and value >= 0 else None

    usage: dict[str, Any] = {
        target: count(raw[source])
        for source, target in (
            ("prompt_tokens", "input"),
            ("completion_tokens", "output"),
            ("total_tokens", "totalTokens"),
        )
        if count(raw.get(source)) is not None
    }
    details = raw.get("prompt_tokens_details")
    cached = count(details.get("cached_tokens")) if isinstance(details, Mapping) else None
    if cached is None:
        cached = count(raw.get("prompt_cache_hit_tokens"))
    missed = count(raw.get("prompt_cache_miss_tokens"))
    if "input" not in usage and cached is not None and missed is not None:
        usage["input"] = cached + missed
    if cached is not None:
        if "input" not in usage or cached <= usage["input"]:
            usage["cacheRead"] = cached
            if "input" in usage:
                usage["input"] -= cached
    return usage


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value}")


async def _sse(response: httpx.Response) -> AsyncIterator[str]:
    data: list[str] = []
    async for line in response.aiter_lines():
        if not line:
            if data:
                yield "\n".join(data)
                data.clear()
        elif line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)


def stream_chat_completions(
    model: Model,
    context: Mapping[str, Any],
    options: Mapping[str, Any],
    *,
    api_key: str,
    http_client: httpx.AsyncClient | None = None,
) -> AssistantMessageEventStream:
    """Translate a Chat Completions SSE response to shared model events."""
    stream = AssistantMessageEventStream()
    message: dict[str, Any] = {
        "role": "assistant",
        "content": [],
        "api": model.get("api", "openai-completions"),
        "provider": model.get("provider", "openai-compatible"),
        "model": model["id"],
        "stopReason": "stop",
        "timestamp": now_ms(),
    }
    published = False
    retryable_response = True
    response_headers = httpx.Headers()

    def emit(event_type: str, **fields: Any) -> None:
        nonlocal published
        published = True
        stream.push({"type": event_type, "partial": copy.deepcopy(message), **fields})

    async def request(client: httpx.AsyncClient, payload: Any) -> None:
        nonlocal retryable_response, response_headers
        started = time.monotonic()
        if signal := options.get("signal"):
            signal.throw_if_aborted()
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"}
        headers.update(options.get("headers") or {})
        async with client.stream(
            "POST",
            model["baseUrl"].rstrip("/") + "/chat/completions",
            json=payload,
            headers=headers,
            timeout=options.get("timeoutMs", 60_000) / 1000,
            extensions={"aster_agent": options["taskAgent"]} if options.get("taskAgent") else None,
        ) as response:
            # A known permanent status stays permanent even if reading its
            # error body subsequently times out or disconnects.
            response_headers = response.headers
            retryable_response = (
                response.is_success or response.status_code in TRANSIENT_STATUSES
            ) and response.headers.get("x-should-retry") != "false"
            if callback := options.get("onResponse"):
                await maybe_await(callback({"status": response.status_code, "headers": dict(response.headers)}))
            if not response.is_success:
                message["httpStatus"] = response.status_code
                body = (await response.aread()).decode("utf-8", errors="replace")
                try:
                    failure = provider_failure(json.loads(body), response.status_code)
                    if failure.code in {
                        "context_overflow",
                        "invalid_api_key",
                        "insufficient_quota",
                        "billing_hard_limit_reached",
                        "quota_exceeded",
                    }:
                        raise failure
                except json.JSONDecodeError:
                    pass
                raise httpx.HTTPStatusError(
                    f"Chat Completions HTTP {response.status_code}: {body}",
                    request=response.request,
                    response=response,
                )
            emit("start")
            reason = None
            block_indexes: dict[str, int] = {}
            tool_indexes: dict[int, int] = {}
            tool_ids: dict[str, int] = {}
            tool_arguments: dict[int, str] = {}
            async for data in _sse(response):
                if data == "[DONE]":
                    break
                raw = json.loads(data)
                if raw.get("error"):
                    raise provider_failure(raw)
                if raw.get("id"):
                    message.setdefault("responseId", raw["id"])
                if raw.get("model") and raw["model"] != model["id"]:
                    message.setdefault("responseModel", raw["model"])
                if raw.get("usage") is not None:
                    message["usage"] = _usage(raw["usage"])
                choices = raw.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                delta = choice.get("delta") or {}
                for kind, source in (("thinking", "reasoning_content"), ("text", "content")):
                    value = delta.get(source)
                    if not value:
                        continue
                    message.setdefault("timeToFirstTokenMs", (time.monotonic() - started) * 1000)
                    if kind not in block_indexes:
                        block_indexes[kind] = len(message["content"])
                        block = {"type": kind, kind: ""}
                        if kind == "thinking":
                            block["thinkingSignature"] = source
                        message["content"].append(block)
                        emit(f"{kind}_start", contentIndex=block_indexes[kind])
                    index = block_indexes[kind]
                    message["content"][index][kind] += value
                    emit(f"{kind}_delta", contentIndex=index, delta=value)
                for call in delta.get("tool_calls") or []:
                    message.setdefault("timeToFirstTokenMs", (time.monotonic() - started) * 1000)
                    stream_index = call.get("index")
                    call_id = call.get("id")
                    if stream_index is not None and (type(stream_index) is not int or stream_index < 0):
                        raise ValueError("Tool call index must be a non-negative integer")
                    if call_id is not None and (not isinstance(call_id, str) or not call_id):
                        raise ValueError("Tool call ID must be a non-empty string")
                    function = call.get("function") or {}
                    tool_index = tool_indexes.get(stream_index) if stream_index is not None else None
                    if tool_index is None and call_id:
                        tool_index = tool_ids.get(call_id)
                    if tool_index is None:
                        if stream_index is None and not call_id:
                            raise ValueError("Tool call delta has neither an index nor an ID")
                        tool_index = len(message["content"])
                        message["content"].append(
                            {
                                "type": "toolCall",
                                "id": "",
                                "name": "",
                                "arguments": {},
                            }
                        )
                        tool_arguments[tool_index] = ""
                        emit("toolcall_start", contentIndex=tool_index)
                    block = message["content"][tool_index]
                    if stream_index is not None:
                        if tool_index in tool_indexes.values() and tool_indexes.get(stream_index) != tool_index:
                            raise ValueError("Conflicting tool call indexes for the same ID")
                        tool_indexes[stream_index] = tool_index
                    if call_id:
                        if (block["id"] and block["id"] != call_id) or tool_ids.get(call_id, tool_index) != tool_index:
                            raise ValueError("Conflicting tool call IDs in response")
                        block["id"] = call_id
                        tool_ids[call_id] = tool_index
                    block["name"] += function.get("name") or ""
                    value = function.get("arguments") or ""
                    tool_arguments[tool_index] += value
                    emit("toolcall_delta", contentIndex=tool_index, delta=value)
                if choice.get("finish_reason") is not None:
                    reason = choice["finish_reason"]
            if reason not in {"stop", "length", "tool_calls"}:
                if reason is None:
                    raise ProviderFailure("Stream ended without a supported finish_reason", "stream_closed", True)
                raise ValueError(f"Stream ended without a supported finish_reason: {reason!r}")
            if tool_arguments and reason == "stop":
                raise ValueError("Tool calls require finish_reason 'tool_calls' to execute")
            if reason == "tool_calls" and not tool_arguments:
                raise ValueError("finish_reason 'tool_calls' received with no tool calls")
            message["stopReason"] = "toolUse" if reason == "tool_calls" else reason
            for index, arguments in tool_arguments.items():
                block = message["content"][index]
                if not block["id"]:
                    raise ValueError("Tool call is missing its ID")
                if not block["name"]:
                    raise ValueError(f"Tool call {block['id']!r} is missing its name")
                try:
                    block["arguments"] = json.loads(arguments, parse_constant=_reject_json_constant)
                    if is_deepseek(model):
                        block["argumentsJson"] = arguments
                except ValueError as error:
                    if reason != "length":
                        raise ValueError(f"Invalid JSON arguments for tool call {block['id']!r}: {error}") from error
                    # Keep unparseable previews empty. The loop rejects the entire
                    # length-truncated batch and feeds the failure back to the model.
            message["durationMs"] = (time.monotonic() - started) * 1000
            for index, block in enumerate(message["content"]):
                kind = block["type"]
                if kind == "toolCall":
                    emit("toolcall_end", contentIndex=index, toolCall=copy.deepcopy(block))
                else:
                    emit(f"{kind}_end", contentIndex=index, content=block[kind])

    async def request_with_retries(client: httpx.AsyncClient, payload: Any) -> None:
        nonlocal published, retryable_response, response_headers
        retries = options.get("maxRetries", 2)
        stream_retries = options.get("streamMaxRetries", 0)
        base_delay = options.get("retryBaseDelayMs", 100)
        delay_cap = options.get("maxRetryDelayMs", 1000)
        timeout = options.get("timeoutMs", 60_000)
        if type(retries) is not int or retries < 0:
            raise ValueError("maxRetries must be a non-negative integer")
        if type(stream_retries) is not int or stream_retries < 0:
            raise ValueError("streamMaxRetries must be a non-negative integer")
        if not isinstance(base_delay, (int, float)) or not math.isfinite(base_delay) or base_delay < 0:
            raise ValueError("retryBaseDelayMs must be finite and non-negative")
        if not isinstance(delay_cap, (int, float)) or not math.isfinite(delay_cap) or delay_cap < 0:
            raise ValueError("maxRetryDelayMs must be finite and non-negative")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeoutMs must be finite and positive")
        request_failures = stream_failures = 0
        for attempt in range(retries + stream_retries + 1):
            if signal := options.get("signal"):
                signal.throw_if_aborted()
            reservation = None
            budget = options.get("taskBudget")
            attempt_payload = copy.deepcopy(payload)
            if budget is not None:
                reservation = budget.reserve(
                    attempt_payload, agent=options.get("taskUsageAgent") or "unknown", retry=attempt > 0
                )
            published = False
            retryable_response = True
            response_headers = httpx.Headers()
            failure: BaseException | None = None
            try:
                async with asyncio.timeout(timeout / 1000):
                    await request(client, attempt_payload)
                return
            except (httpx.HTTPStatusError, httpx.TransportError, TimeoutError, ProviderFailure) as error:
                _, transient = failure_info(error)
                if not transient or not retryable_response:
                    raise
                if published:
                    if stream_failures >= stream_retries:
                        raise
                    stream_failures += 1
                else:
                    if request_failures >= retries:
                        raise
                    request_failures += 1
                failure = error
            finally:
                if reservation is not None and budget is not None:
                    budget.settle(reservation, message.get("usage"))
            if failure is not None:
                code, _ = failure_info(failure)
                failed = copy.deepcopy(message) if published else None
                if failed is not None:
                    failed.update(stopReason="error", errorMessage=str(failure), errorCode=code, retryable=True)
                delay = retry_delay_ms(base_delay, delay_cap, attempt + 1, response_headers)
                retry_event = {
                    "type": "retry",
                    "attempt": attempt + 1,
                    "retryKind": "stream" if published else "request",
                    "delayMs": delay,
                    "errorCode": code,
                    "error": failed,
                }
                stream.push(retry_event)
                # A replacement is a new response, never concatenated with the abandoned attempt.
                for key in list(message):
                    if key not in {"role", "api", "provider", "model", "timestamp"}:
                        del message[key]
                message.update(content=[], stopReason="stop")
                await asyncio.sleep(delay / 1000)
                if signal := options.get("signal"):
                    signal.throw_if_aborted()

    async def run() -> object:
        signal = options.get("signal")
        remove_abort: Callable[[], None] | None = None
        try:
            if signal is not None:
                signal.throw_if_aborted()
                task = asyncio.current_task()
                assert task is not None
                remove_abort = signal.add_callback(task.cancel)
            payload = _payload(model, context, options)
            if callback := options.get("onPayload"):
                replacement = await maybe_await(callback(payload))
                if replacement is not None:
                    payload = replacement
            if http_client is None:
                async with httpx.AsyncClient() as client:
                    await request_with_retries(client, payload)
            else:
                await request_with_retries(http_client, payload)
            if signal is not None:
                signal.throw_if_aborted()
            stream.push({"type": "done", "reason": message["stopReason"], "message": message})
        except (Exception, asyncio.CancelledError) as error:
            reason = "aborted" if isinstance(error, asyncio.CancelledError) or (signal and signal.aborted) else "error"
            message["stopReason"] = reason
            message["errorMessage"] = str(error) or type(error).__name__
            message["errorCode"], message["retryable"] = failure_info(error)
            if not retryable_response:
                message["retryable"] = False
            if reason == "aborted":
                message.update(errorCode="cancelled", retryable=False)
            if isinstance(error, httpx.HTTPStatusError):
                message["httpStatus"] = error.response.status_code
            stream.push({"type": "error", "reason": reason, "error": message})
        finally:
            if remove_abort is not None:
                remove_abort()
            stream.end()
        return None

    stream.attach_task(asyncio.create_task(run()))
    return stream
