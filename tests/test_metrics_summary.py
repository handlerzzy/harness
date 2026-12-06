import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "evaluation/agent-engineering-metrics/summarize.py"


def test_offline_summary_counts_delivery_and_tool_outcomes(tmp_path):
    agent = tmp_path / "attempt" / "run" / "single-task" / "trial" / "agent"
    agent.mkdir(parents=True)
    events = [
        {"type": "tool_execution_start", "tool_call_id": "a", "toolName": "bash", "timestamp": 1},
        {"type": "tool_execution_end", "tool_call_id": "a", "toolName": "bash", "timestamp": 3, "isError": False},
        {"type": "tool_execution_start", "tool_call_id": "b", "toolName": "bash", "timestamp": 4},
        {"type": "tool_execution_end", "tool_call_id": "b", "toolName": "bash", "timestamp": 5, "isError": True},
    ]
    (agent / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    (agent / "session.json").write_text(
        json.dumps(
            [{"type": "message", "message": {"role": "toolResult", "toolCallId": "b", "details": {"cancelled": True}}}]
        )
    )
    (agent / "report.json").write_text(
        json.dumps(
            {"budget_breakdown": {"by_agent": {"main": {"attempts": 1}}, "by_retry": {"initial": {"attempts": 1}}}}
        )
    )
    attempt = {
        "path": str(tmp_path / "attempt"),
        "reason": "failed",
        "budget": {
            "attempts": 1,
            "known_input_tokens": 100,
            "known_output_tokens": 10,
            "cache_read_tokens": 80,
            "cache_miss_tokens": 20,
            "cache_usage_attempts": 1,
        },
        "agent_result": {"patch_complete": True},
        "grading": {"status": "graded", "reward": 1},
    }
    data = {
        "price_cny_per_million": {"cache_read": 0.04, "uncached_input": 2, "output": 8},
        "tasks": [
            {"order": 1, "task_id": "one", "repository": "repo", "attempts": [attempt]},
            {"order": 2, "task_id": "two", "repository": "repo", "attempts": []},
        ],
    }
    source = tmp_path / "source.json"
    source.write_text(json.dumps(data))
    out = tmp_path / "out.json"
    report = tmp_path / "out.md"
    subprocess.run([sys.executable, str(SCRIPT), str(source), "--json", str(out), "--report", str(report)], check=True)
    result = json.loads(out.read_text())
    assert result["summary"]["official_pass"] == {"numerator": 1, "denominator": 1}
    assert result["summary"]["delivery"] == {"numerator": 0, "denominator": 1}
    assert result["summary"]["not_started"] == 1
    assert result["summary"]["tools"]["bash"]["success"] == {"numerator": 1, "denominator": 1}
    assert result["summary"]["tools"]["bash"]["cancelled"] == 1
    assert result["summary"]["workers"]["delegated_tasks"] == 0
    assert result["summary"]["workers"]["success_rate"] is None
    assert result["summary"]["usage"]["known_cost_cny"] == 0.0001232
    assert result["summary"]["usage_breakdown"]["by_agent"]["main"]["attempts"] == 1
    assert result["summary"]["usage_breakdown"]["by_retry"]["initial"]["attempts"] == 1
    assert "无样本" in report.read_text()
