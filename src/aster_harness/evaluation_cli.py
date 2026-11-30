"""Run a versioned development task using a replay or an explicitly enabled live model."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from typing import Any, cast

import httpx

from .evaluation import evaluate
from .evaluation_replay import Replay, ReplayCall
from .repository_task import TaskConfig
from .types import ThinkingLevel


async def run(args: argparse.Namespace) -> int:
    manifest: dict[str, Any] = json.loads((args.task / "task.json").read_text())
    rule = (args.task / "rule.json").read_text()
    replay = None
    client = None
    if args.script:
        data = json.loads(args.script.read_text())
        calls = [
            ReplayCall(item["agent"], item["ordinal"], item["action"], item.get("content", "").encode())
            for item in data
        ]
        replay = Replay("main", calls)
        client = httpx.AsyncClient(transport=replay.transport())
        api_key, base_url, model = "scripted", "https://example.invalid/v1", "script"
    else:
        api_key = os.environ.get("ASTER_API_KEY", "")
        if not api_key or not args.base_url or not args.model:
            raise ValueError("live mode requires ASTER_API_KEY, --base-url and --model")
        base_url, model = args.base_url, args.model
    try:
        report = await evaluate(
            TaskConfig(
                repository=args.task / "baseline",
                storage_dir=args.output,
                image=args.image or manifest["image"],
                goal=manifest["goal"],
                api_key=api_key,
                base_url=base_url,
                model_id=model,
                context_window=args.context_window,
                max_tokens=args.max_tokens,
                provider=args.provider,
                thinking_level=cast(ThinkingLevel, args.thinking_level),
                max_model_attempts=args.max_model_attempts,
                token_budget=args.token_budget,
                collaboration=not args.no_collaboration,
                http_client=client,
            ),
            rule=rule,
            mode="script" if replay else "live",
            task_name=manifest["id"],
            check_replay=replay.assert_complete if replay else None,
            input_price_per_million=args.input_price_per_million,
            output_price_per_million=args.output_price_per_million,
            currency=args.currency,
            cached_input_price_per_million=args.cached_input_price_per_million,
        )
    finally:
        if client:
            await client.aclose()
    print(json.dumps(report, ensure_ascii=False))
    success = (
        report["execution"]["reason"] == "completed"
        and report["independent_acceptance"]["status"] == "passed"
        and (not replay or cast(dict[str, str], report["replay"])["status"] == "complete")
    )
    return 0 if success else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--script", type=Path)
    mode.add_argument("--live", action="store_true")
    parser.add_argument("--image")
    parser.add_argument("--base-url")
    parser.add_argument("--model")
    parser.add_argument("--provider", default="openai-compatible")
    parser.add_argument(
        "--thinking-level", choices=("off", "minimal", "low", "medium", "high", "xhigh", "max"), default="high"
    )
    parser.add_argument("--context-window", type=int, default=8192)
    parser.add_argument("--max-tokens", type=int, default=1024)
    parser.add_argument("--max-model-attempts", type=int, default=40)
    parser.add_argument("--token-budget", type=int, default=200_000)
    parser.add_argument("--no-collaboration", action="store_true")
    parser.add_argument("--input-price-per-million", type=float)
    parser.add_argument("--cached-input-price-per-million", type=float)
    parser.add_argument("--output-price-per-million", type=float)
    parser.add_argument("--currency")
    args = parser.parse_args()
    prices = (args.input_price_per_million, args.output_price_per_million, args.currency)
    if any(value is not None for value in prices) and any(value is None for value in prices):
        parser.error("provide both token prices and a currency together")
    if any(value is not None and (not 0 <= value < float("inf")) for value in prices[:2]):
        parser.error("token prices must be finite nonnegative numbers")
    cached_price = args.cached_input_price_per_million
    if cached_price is not None and (args.input_price_per_million is None or not 0 <= cached_price < float("inf")):
        parser.error("cached input price requires configured prices and must be finite and nonnegative")
    try:
        return asyncio.run(run(args))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(2, f"evaluation unavailable: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
