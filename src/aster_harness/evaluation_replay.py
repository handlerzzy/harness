"""Strict scripted HTTP responses for repository-task regression runs."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Literal

import httpx


@dataclass(frozen=True)
class ReplayCall:
    agent: str
    ordinal: int
    action: Literal["response", "interrupt", "exception", "wait"]
    content: bytes = b""


class _InterruptedStream(httpx.AsyncByteStream):
    def __init__(self, content: bytes) -> None:
        self.content = content

    async def __aiter__(self):  # type: ignore[no-untyped-def]
        yield self.content
        raise httpx.ReadError("scripted stream interruption")


class Replay:
    """Match each call to one agent's explicitly numbered script."""

    def __init__(self, agent: str, calls: list[ReplayCall]) -> None:
        if not agent or any(call.agent != agent or call.ordinal != i for i, call in enumerate(calls, 1)):
            raise ValueError("replay calls must match the agent and consecutive ordinals")
        if any(call.action not in {"response", "interrupt", "exception", "wait"} for call in calls):
            raise ValueError("unknown replay action")
        self.calls = tuple(calls)
        self.index = 0
        self.extra = False

    def transport(self) -> httpx.AsyncBaseTransport:
        async def respond(request: httpx.Request) -> httpx.Response:
            if self.index >= len(self.calls):
                self.extra = True
                raise ValueError("unexpected replay call")
            call = self.calls[self.index]
            self.index += 1
            if call.action == "exception":
                raise httpx.ConnectError("scripted connection failure", request=request)
            if call.action == "wait":
                await asyncio.Event().wait()
            if call.action == "interrupt":
                return httpx.Response(200, stream=_InterruptedStream(call.content))
            return httpx.Response(200, content=call.content)

        return httpx.MockTransport(respond)

    def assert_complete(self) -> None:
        if self.extra:
            raise ValueError("unexpected replay call")
        if self.index != len(self.calls):
            raise ValueError(f"missing replay calls: {len(self.calls) - self.index}")
