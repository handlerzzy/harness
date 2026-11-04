"""Run a prompt against a configured Chat Completions endpoint."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from _common import display_event, model_options

from aster_harness import create_harness, create_session, open_session


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Aster Harness: run a prompt with optional coding tools.")
    parser.add_argument("prompt", help="Task or message to send to the model")
    parser.add_argument("--cwd", type=Path, default=Path(os.environ.get("MODEL_CWD", ".")), help="Working directory")
    parser.add_argument("--tools", action="store_true", help="Enable read/write/edit/bash tools")
    sessions = parser.add_mutually_exclusive_group()
    sessions.add_argument(
        "--session", type=Path, default=os.environ.get("MODEL_SESSION"), help="Reopen a JSONL Session"
    )
    sessions.add_argument(
        "--sessions-root", type=Path, default=os.environ.get("MODEL_SESSIONS_ROOT"), help="Save a new JSONL Session"
    )
    return parser.parse_args()


async def run(args: argparse.Namespace) -> int:
    try:
        connection = model_options()
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    if not args.cwd.is_dir():
        print(f"Working directory does not exist: {args.cwd}", file=sys.stderr)
        return 2
    if args.session and args.sessions_root:
        print("Choose either MODEL_SESSION/--session or MODEL_SESSIONS_ROOT/--sessions-root.", file=sys.stderr)
        return 2
    session = (
        await open_session(args.session)
        if args.session
        else await create_session(cwd=args.cwd, sessions_root=args.sessions_root)
    )
    metadata = await session.get_metadata()
    if metadata.get("path"):
        print(f"Session: {metadata['path']}", file=sys.stderr)
    harness = create_harness(
        **connection,
        cwd=args.cwd,
        builtin_tools=args.tools,
        session=session,
        system_prompt="You are a concise assistant. Use tool results to support your answers.",
    )

    unsubscribe = harness.subscribe(display_event)
    try:
        result = await harness.prompt(args.prompt)
    finally:
        unsubscribe()
    print()
    reason = result.get("stopReason")
    if reason != "stop":
        print(f"[{reason}] {result.get('errorMessage', 'The model did not complete normally.')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(run(parse_args())))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
