#!/usr/bin/env python3
"""Offline summary of the 2026-12-04 evaluation's recorded attempts."""
# ruff: noqa: RUF001

import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path


def ratio(n, d):
    return {"numerator": n, "denominator": d} if d else None


def read_attempt(attempt):
    root = Path(attempt.get("path", "/nonexistent"))
    agents = list(root.glob("run/single-task/*/agent"))
    result = {
        "session_available": False,
        "events_available": False,
        "tools": [],
        "latency_ms": [],
        "first_token_ms": [],
        "retries": [],
        "event_types": {},
        "command_exit_codes": {},
        "budget_breakdown": None,
    }
    if len(agents) != 1:
        return result
    agent = agents[0]
    cancelled = set()
    session = agent / "session.json"
    if session.exists():
        result["session_available"] = True
        for entry in json.loads(session.read_text()):
            message = entry.get("message", {})
            if message.get("role") == "toolResult" and (message.get("details") or {}).get("cancelled"):
                cancelled.add(message.get("toolCallId"))
            if message.get("role") == "assistant":
                for key, output in [("durationMs", "latency_ms"), ("timeToFirstTokenMs", "first_token_ms")]:
                    if isinstance(message.get(key), (int, float)):
                        result[output].append(message[key])
    report = agent / "report.json"
    if report.exists():
        report_data = json.loads(report.read_text())
        result["budget_breakdown"] = report_data.get("budget_breakdown")
        commands = report_data.get("commands", [])
        result["command_exit_codes"] = dict(
            Counter(str(c["exit_code"]) for c in commands if c.get("exit_code") is not None)
        )
    events = agent / "events.jsonl"
    if not events.exists():
        return result
    result["events_available"] = (attempt.get("agent_result") or {}).get("trace_complete") is not False
    starts = {}
    types = Counter()
    with events.open() as stream:
        for line in stream:
            # Streaming deltas contain no metrics used here and dominate the trace.
            if '"type": "message_update"' in line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                result["events_available"] = False
                continue
            typ = event.get("type")
            types[typ] += 1
            key = (event.get("agent_id"), event.get("run_id"), event.get("tool_call_id"))
            if typ == "tool_execution_start":
                starts[key] = event
            elif typ == "tool_execution_end":
                start = starts.pop(key, None)
                seconds = None
                if (
                    start
                    and isinstance(start.get("timestamp"), (int, float))
                    and isinstance(event.get("timestamp"), (int, float))
                ):
                    seconds = event["timestamp"] - start["timestamp"]
                error = event.get("isError")
                state = (
                    "cancelled"
                    if key[2] in cancelled
                    else "unknown"
                    if error is None
                    else "failure"
                    if error
                    else "success"
                )
                result["tools"].append(
                    {
                        "name": event.get("toolName") or (start or {}).get("toolName") or "unknown",
                        "state": state,
                        "seconds": seconds,
                        "call_id": key[2],
                    }
                )
            elif typ == "model_retry":
                result["retries"].append({k: event.get(k) for k in ("attempt", "retryKind", "delayMs", "errorCode")})
    for key, event in starts.items():
        result["tools"].append(
            {"name": event.get("toolName") or "unknown", "state": "unfinished", "seconds": None, "call_id": key[2]}
        )
    result["event_types"] = dict(types)
    return result


def summarize(data):
    prices = data["price_cny_per_million"]
    totals = Counter()
    outcomes = Counter()
    tools = defaultdict(Counter)
    tool_seconds = defaultdict(list)
    latency = []
    first_token = []
    retries = []
    event_types = Counter()
    exit_codes = Counter()
    rows = []
    duration_seconds = 0.0
    breakdown = {"by_agent": defaultdict(Counter), "by_retry": defaultdict(Counter)}
    breakdown_coverage = 0
    for task in data["tasks"]:
        row = {"order": task["order"], "task_id": task["task_id"], "repository": task["repository"], "attempts": []}
        for attempt in task.get("attempts", []):
            budget = attempt.get("budget")
            agent_result = attempt.get("agent_result") or {}
            grading = attempt.get("grading") or {}
            started = budget is not None or bool(agent_result)
            if not started:
                totals["facility_failures"] += 1
            else:
                totals["started"] += 1
            for k in (
                "attempts",
                "known_input_tokens",
                "known_output_tokens",
                "cache_read_tokens",
                "cache_miss_tokens",
                "cache_usage_attempts",
                "unknown_attempts",
            ):
                totals[k] += (budget or {}).get(k, 0) or 0
            cost = None
            if budget and all(
                budget.get(k) is not None for k in ("cache_read_tokens", "cache_miss_tokens", "known_output_tokens")
            ):
                cost = (
                    budget["cache_read_tokens"] * prices["cache_read"]
                    + budget["cache_miss_tokens"] * prices["uncached_input"]
                    + budget["known_output_tokens"] * prices["output"]
                ) / 1_000_000
                totals["known_cost"] += cost
            elif started:
                totals["missing_cost_attempts"] += 1
            graded = grading.get("status") == "graded" and grading.get("reward") is not None
            passed = graded and grading["reward"] == 1
            outcome = (
                "pass"
                if passed
                else "fail"
                if graded
                else "ungradeable"
                if grading.get("status") in ("ungradeable", "failed")
                else "ungraded"
            )
            if started:
                outcomes[outcome] += 1
            normal = attempt.get("reason") == "completed"
            patch = agent_result.get("patch_complete") is True and grading.get("patch_complete") is True
            delivery = bool(started and normal and patch and passed)
            totals["normal"] += int(started and normal)
            totals["patch_complete"] += int(started and patch)
            totals["delivery"] += int(delivery)
            details = read_attempt(attempt) if started else None
            if details:
                if details["budget_breakdown"] is not None:
                    breakdown_coverage += 1
                    for view in breakdown:
                        for label, values in details["budget_breakdown"].get(view, {}).items():
                            breakdown[view][label].update(
                                {k: v for k, v in values.items() if isinstance(v, (int, float))}
                            )
                totals["sessions"] += int(details["session_available"])
                totals["event_files"] += int(details["events_available"])
                latency.extend(details["latency_ms"])
                first_token.extend(details["first_token_ms"])
                retries.extend(details["retries"])
                event_types.update(details["event_types"])
                exit_codes.update(details["command_exit_codes"])
                for call in details["tools"]:
                    tools[call["name"]][call["state"]] += 1
                    if call["seconds"] is not None:
                        tool_seconds[call["name"]].append(call["seconds"])
                    else:
                        tools[call["name"]]["unpaired_duration"] += 1
            duration = None
            if attempt.get("started_at") and attempt.get("ended_at"):
                duration = (
                    datetime.fromisoformat(attempt["ended_at"]) - datetime.fromisoformat(attempt["started_at"])
                ).total_seconds()
                duration_seconds += duration
            row["attempts"].append(
                {
                    "source": attempt.get("path"),
                    "started": started,
                    "reason": attempt.get("reason"),
                    "duration_seconds": duration,
                    "official": outcome if started else "not_started",
                    "reward": grading.get("reward"),
                    "normal": normal if started else None,
                    "patch_complete": patch if started else None,
                    "delivery": delivery if started else None,
                    "agent_result": agent_result or None,
                    "grading": grading or None,
                    "budget": budget,
                    "known_cost_cny": round(cost, 9) if cost is not None else None,
                    "details": details,
                }
            )
        rows.append(row)
    tool_summary = {}
    for name, count in sorted(tools.items()):
        samples = tool_seconds[name]
        tool_summary[name] = {
            **count,
            "success": ratio(count["success"], count["success"] + count["failure"]),
            "cancelled": count["cancelled"],
            "unfinished": count["unfinished"],
            "unknown": count["unknown"],
            "duration_samples": len(samples),
            "duration_seconds_sum": round(sum(samples), 3),
        }
    known_cost = round(totals["known_cost"], 9)
    summary = {
        "attempt_duration_seconds_sum": round(duration_seconds, 3),
        "planned": len(rows),
        "not_started": sum(not any(a["started"] for a in r["attempts"]) for r in rows),
        "started_attempts": totals["started"],
        "facility_failures": totals["facility_failures"],
        "official": dict(outcomes),
        "official_pass": ratio(outcomes["pass"], outcomes["pass"] + outcomes["fail"]),
        "normal": ratio(totals["normal"], totals["started"]),
        "patch_complete": ratio(totals["patch_complete"], totals["started"]),
        "delivery": ratio(totals["delivery"], totals["started"]),
        "usage": {
            k: totals[k]
            for k in (
                "attempts",
                "known_input_tokens",
                "known_output_tokens",
                "cache_read_tokens",
                "cache_miss_tokens",
                "cache_usage_attempts",
                "unknown_attempts",
                "missing_cost_attempts",
            )
        },
        "usage_breakdown": {view: dict(groups) for view, groups in breakdown.items()},
        "usage_breakdown_attempts": breakdown_coverage,
        "tools": tool_summary,
        "command_exit_codes": dict(exit_codes),
        "latency": {
            "response_samples": len(latency),
            "response_ms_sum": round(sum(latency), 3),
            "first_token_samples": len(first_token),
            "first_token_ms_sum": round(sum(first_token), 3),
        },
        "retries": retries,
        "event_types": dict(event_types),
        "coverage": {"sessions": totals["sessions"], "complete_event_files": totals["event_files"]},
        "workers": {
            "delegated_tasks": 0
            if totals["event_files"] == totals["started"]
            and not any("worker" in str(k) or "child" in str(k) for k in event_types)
            else None,
            "success_rate": None,
        },
    }
    summary["usage"]["known_cost_cny"] = known_cost
    summary["usage"]["cost_per_pass_cny"] = (
        round(known_cost / outcomes["pass"], 6)
        if outcomes["pass"] and not totals["missing_cost_attempts"] and not totals["unknown_attempts"]
        else None
    )
    summary["usage"]["known_cost_per_pass_cny"] = round(known_cost / outcomes["pass"], 6) if outcomes["pass"] else None
    summary["usage"]["cache_ratio"] = ratio(
        totals["cache_read_tokens"], totals["cache_read_tokens"] + totals["cache_miss_tokens"]
    )
    summary["usage"]["requests_without_cache_detail"] = totals["attempts"] - totals["cache_usage_attempts"]
    return {"source_price": prices, "summary": summary, "tasks": rows}


def render(result):
    s = result["summary"]
    u = s["usage"]
    lines = [
        "# 50 题评测：离线工程指标汇总",
        "",
        f"各次尝试耗时合计 {s['attempt_duration_seconds_sum']} 秒（含并行及设施失败，非整批墙钟）。",
        f"计划 {s['planned']} 题；启动 Agent {s['started_attempts']} 次；未启动题 {s['not_started']}；模型前设施失败 {s['facility_failures']} 次。",
        f"官方结果：{s['official']}；通过率 {s['official_pass']}。正常结束 {s['normal']}；评分补丁完整 {s['patch_complete']}；端到端交付 {s['delivery']}。",
        f"已知输入 {u['known_input_tokens']}（其中缓存读取 {u['cache_read_tokens']}）、输出 {u['known_output_tokens']} token；缓存比例 {u['cache_ratio']}。请求 {u['attempts']}，有缓存明细 {u['cache_usage_attempts']}，缺失 {u['requests_without_cache_detail']}，未知用量 {u['unknown_attempts']}。",
        f"已知费用估算 {u['known_cost_cny']} 元；已知费用/通过数 {u['known_cost_per_pass_cny']} 元；完整单位通过成本 {u['cost_per_pass_cny']}（未知用量存在时为空）。价格见 JSON，输入包含缓存，不叠加计算。",
        f"Session 覆盖 {s['coverage']['sessions']}/{s['started_attempts']}；事件文件完整读取 {s['coverage']['complete_event_files']}/{s['started_attempts']}。响应延迟统计：{s['latency']}。",
        "",
        "## 工具和协作",
        "",
    ]
    for name, tool in s["tools"].items():
        lines.append(f"- {name}: {tool}")
    lines += [
        f"命令退出码：{s['command_exit_codes']}。",
        f"重试事件：{len(s['retries'])}；详情见 JSON。",
        f"发生委派的题数：{s['workers']['delegated_tasks']}；worker 完成、并发、集成与验证无样本或数据不足。",
        f"主子 Agent、首次请求及重试用量拆分：覆盖 {s['usage_breakdown_attempts']}/{s['started_attempts']} 次尝试，详情见 JSON；两个视图不相加。",
        "上下文压缩、压缩前后大小与费用：无样本或数据不足。",
        "",
        "## 逐题",
        "",
        "| 序号 | 任务 | 状态 | 停止原因 | 耗时秒 | 已知费用元 | 原始产物 |",
        "| ---: | --- | --- | --- | ---: | ---: | --- |",
    ]
    for row in result["tasks"]:
        if not row["attempts"]:
            lines.append(f"| {row['order']} | {row['task_id']} | 未执行 | — | — | — | — |")
        for a in row["attempts"]:
            lines.append(
                f"| {row['order']} | {row['task_id']} | {a['official']} | {a['reason']} | {round(a['duration_seconds'], 1) if a['duration_seconds'] is not None else '未知'} | {a['known_cost_cny']} | `{a['source']}` |"
            )
    lines += [
        "",
        "历史三题属于另一配置，未混入本批：4 次模型尝试，3 次官方通过、1 次无法评分；输入 4,755,739（含缓存）、输出 76,765 token，费用未知。原记录见 `.scratch/agent-capability-evaluation/pilot-installed-20261202/results.md`。",
        "具体 verifier 失败原因未自动归类。耗时为尝试墙钟时间，并发任务不应相加当作整批墙钟。",
        "无样本与未采集分开解释：零事件仅基于已读取轨迹；轨迹缺失或截断时无法推断不存在。",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--json", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    args = parser.parse_args()
    result = summarize(json.loads(args.source.read_text()))
    args.json.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    args.report.write_text(render(result))


if __name__ == "__main__":
    main()
