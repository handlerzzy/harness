from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from aster_harness._task_delegation import Delegation
from aster_harness.abort import AbortController
from aster_harness.repository_task import RepositoryTask


async def test_abort_at_notification_arrival_keeps_notification_for_next_wait() -> None:
    controller = AbortController()
    notification = {"type": "message", "message": "evidence ready"}
    trigger = True
    delegation: Delegation

    class Task:
        def _check_stopped(self) -> None:
            pass

        def _emit(self, event: dict[str, Any]) -> None:
            nonlocal trigger
            if event["type"] == "child_waiting" and trigger:
                trigger = False
                delegation.notifications.put_nowait(notification)
                controller.abort()

    delegation = Delegation(cast(RepositoryTask, Task()), lambda: None)  # type: ignore[arg-type,return-value]
    with pytest.raises(asyncio.CancelledError):
        await delegation.wait_notification(1, controller.signal)
    assert await delegation.wait_notification(0, None) == notification
