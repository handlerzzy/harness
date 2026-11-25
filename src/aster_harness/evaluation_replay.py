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
        if not agent:
            raise ValueError("default agent is required")
        self.agent = agent
        self.calls: dict[str, list[ReplayCall]] = {}
        for call in calls:
            group = self.calls.setdefault(call.agent, [])
            if not call.agent or call.ordinal != len(group) + 1:
                raise ValueError("replay calls must have consecutive ordinals per agent")
            if call.action not in {"response", "interrupt", "exception", "wait"}:
                raise ValueError("unknown replay action")
            group.append(call)
        self.indices = {name: 0 for name in self.calls}
        self.extra = False

    def transport(self) -> httpx.AsyncBaseTransport:
        async def respond(request: httpx.Request) -> httpx.Response:
            agent = request.extensions.get("aster_agent", self.agent)
            calls = self.calls.get(agent, [])
            index = self.indices.get(agent, 0)
            if index >= len(calls):
                self.extra = True
                raise ValueError(f"unexpected replay call for {agent}")
            call = calls[index]
            self.indices[agent] = index + 1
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
        missing = sum(len(calls) - self.indices[agent] for agent, calls in self.calls.items())
        if missing:
            raise ValueError(f"missing replay calls: {missing}")
