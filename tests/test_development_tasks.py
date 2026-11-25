from pathlib import Path

import pytest

from aster_harness.independent_acceptance import accept_patch

ROOT = Path(__file__).resolve().parents[1]


def test_repository_cannot_pass_by_exiting_the_rule_process(tmp_path: Path) -> None:
    import os

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "solution.py").write_text("VALUE = 1\n")
    patch = tmp_path / "attack.patch"
    patch.write_text(
        "diff --git a/solution.py b/solution.py\n--- a/solution.py\n+++ b/solution.py\n"
        "@@ -1 +1,2 @@\n-VALUE = 1\n+import os\n+os._exit(0)\n"
    )
    result = accept_patch(baseline, patch, '{"python_ast": {"solution.py": "VALUE = 2"}}', image)
    assert result.status == "failed"
    unsafe = accept_patch(baseline, patch, "import runpy; runpy.run_path('/work/solution.py'); assert False", image)
    assert unsafe.reason == "unsupported_acceptance_rule"


def test_cross_file_task_requires_both_repairs(tmp_path: Path) -> None:
    import difflib
    import os

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    task = ROOT / "evaluation" / "development" / "discount"
    baseline = task / "baseline"
    changes = {
        "rates.py": "RATE = 0.2\n",
        "price.py": "from rates import RATE\n\ndef discounted(price):\n    return price * (1 - RATE)\n",
    }
    patches = []
    for name, replacement in changes.items():
        original = (baseline / name).read_text()
        patches.append(
            "".join(
                difflib.unified_diff(
                    original.splitlines(True), replacement.splitlines(True), fromfile=f"a/{name}", tofile=f"b/{name}"
                )
            )
        )
    patch = tmp_path / "change.patch"
    rule = (task / "rule.json").read_text()
    patch.write_text(patches[0])
    assert accept_patch(baseline, patch, rule, image).status == "failed"
    patch.write_text("".join(patches))
    assert accept_patch(baseline, patch, rule, image).status == "passed"
    patch.write_text(
        "".join(patches)
        + "diff --git a/rates/__init__.py b/rates/__init__.py\nnew file mode 100644\n"
        + "--- /dev/null\n+++ b/rates/__init__.py\n@@ -0,0 +1 @@\n+RATE = 1\n"
    )
    assert accept_patch(baseline, patch, rule, image).status == "failed"


@pytest.mark.parametrize(
    ("name", "replacement"),
    [
        ("even", "def is_even(n):\n    return n % 2 == 0\n"),
        ("maximum", "def maximum(a, b):\n    return a if a > b else b\n"),
        ("normalize", "def normalize(text):\n    return text.strip().lower()\n"),
    ],
)
def test_other_development_rules_accept_the_repair_and_reject_the_bug(
    tmp_path: Path, name: str, replacement: str
) -> None:
    import difflib
    import os

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    task = ROOT / "evaluation" / "development" / name
    baseline = task / "baseline"
    original = (baseline / "solution.py").read_text()
    patch = tmp_path / "change.patch"
    rule = (task / "rule.json").read_text()

    def diff(content: str) -> str:
        return "".join(
            difflib.unified_diff(
                original.splitlines(True), content.splitlines(True), fromfile="a/solution.py", tofile="b/solution.py"
            )
        )

    patch.write_text(diff(replacement))
    assert accept_patch(baseline, patch, rule, image).status == "passed"
    patch.write_text(diff(original + "# unrelated change\n"))
    assert accept_patch(baseline, patch, rule, image).status == "failed"


def test_development_task_rules_distinguish_buggy_and_fixed_patch(tmp_path: Path) -> None:
    import os

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    task = ROOT / "evaluation" / "development" / "addition"
    baseline = task / "baseline"
    rule = (task / "rule.json").read_text()
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/calculator.py b/calculator.py\n--- a/calculator.py\n+++ b/calculator.py\n"
        "@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    )
    assert accept_patch(baseline, patch, rule, image).status == "passed"
    patch.write_text(patch.read_text().replace("return a + b", "return a * b"))
    assert accept_patch(baseline, patch, rule, image).status == "failed"
    assert (baseline / "calculator.py").read_text() == "def add(a, b):\n    return a - b\n"


async def test_evaluation_records_task_and_independent_acceptance_separately(tmp_path: Path) -> None:
    import json
    import os

    import httpx

    from aster_harness import TaskConfig
    from aster_harness.evaluation import evaluate
    from aster_harness.evaluation_replay import Replay, ReplayCall
    from tests.test_sdk import chunk, sse
    from tests.test_sdk_tools import call, tool_chunk

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    task_path = ROOT / "evaluation" / "development" / "addition"
    response = sse(
        tool_chunk(
            call(
                0,
                json.dumps({"path": "calculator.py", "content": "def add(a, b):\n    return a + b\n"}),
                call_id="edit",
                name="write",
            ),
            finish="tool_calls",
        )
    )
    replay = Replay(
        "main",
        [
            ReplayCall("main", 1, "response", response),
            ReplayCall("main", 2, "response", sse(chunk("done", finish="stop"))),
        ],
    )
    async with httpx.AsyncClient(transport=replay.transport()) as client:
        result = await evaluate(
            TaskConfig(
                repository=task_path / "baseline",
                storage_dir=tmp_path,
                image=image,
                goal="Fix addition",
                api_key="test-key",
                base_url="https://example.invalid/v1",
                model_id="script",
                context_window=4096,
                max_tokens=128,
                http_client=client,
            ),
            rule=(task_path / "rule.json").read_text(),
        )
    replay.assert_complete()
    assert result["execution"]["reason"] == "completed"
    assert result["independent_acceptance"]["status"] == "passed"
    assert result["ordinary_verification"] == "not_run"
    assert result["artifacts"]["patch_complete"] is True


async def test_cancelled_evaluation_stops_task_and_retains_attempt(tmp_path: Path) -> None:
    import asyncio
    import json
    import os

    import httpx

    from aster_harness import TaskConfig
    from aster_harness.evaluation import evaluate

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    started = asyncio.Event()
    closed = asyncio.Event()

    async def respond(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        raise AssertionError("unreachable")

    task_path = ROOT / "evaluation" / "development" / "addition"
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        attempt = asyncio.create_task(
            evaluate(
                TaskConfig(
                    repository=task_path / "baseline",
                    storage_dir=tmp_path,
                    image=image,
                    goal="Fix addition",
                    api_key="test-key",
                    base_url="https://example.invalid/v1",
                    model_id="script",
                    context_window=4096,
                    max_tokens=128,
                    http_client=client,
                ),
                rule=(task_path / "rule.json").read_text(),
            )
        )
        await asyncio.wait_for(started.wait(), 15)
        attempt.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(attempt, 20)
    assert closed.is_set()
    reports = await asyncio.to_thread(lambda: list(tmp_path.glob("*/evaluation.json")))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text())
    assert report["execution"]["reason"] == "cancelled"
    assert report["independent_acceptance"]["status"] == "not_run"


async def test_evaluation_records_startup_failure_without_exposing_credential(tmp_path: Path) -> None:
    import asyncio
    import json

    from aster_harness import TaskConfig
    from aster_harness.evaluation import evaluate

    task_path = ROOT / "evaluation" / "development" / "addition"
    config = TaskConfig(
        repository=task_path / "baseline",
        storage_dir=tmp_path,
        image="bad-image",
        goal="Fix addition",
        api_key="start-secret",
        base_url="https://example.invalid/v1",
        model_id="script",
        context_window=4096,
        max_tokens=128,
    )
    with pytest.raises(ValueError):
        await evaluate(config, rule=(task_path / "rule.json").read_text())
    reports = await asyncio.to_thread(lambda: list(tmp_path.glob("*/evaluation.json")))
    assert len(reports) == 1
    data = reports[0].read_text()
    assert "start-secret" not in data
    assert json.loads(data)["execution"]["reason"] == "startup_failed"


async def test_evaluation_records_missing_baseline(tmp_path: Path) -> None:
    import asyncio
    import json

    from aster_harness import TaskConfig
    from aster_harness.evaluation import evaluate

    config = TaskConfig(
        repository=tmp_path / "missing",
        storage_dir=tmp_path / "out",
        image="sha256:" + "0" * 64,
        goal="fix",
        api_key="key",
        base_url="https://example.invalid/v1",
        model_id="script",
        context_window=4096,
        max_tokens=128,
    )
    with pytest.raises(FileNotFoundError):
        await evaluate(config, rule='{"python_ast": {"value.py": "VALUE = 2"}}')
    reports = await asyncio.to_thread(lambda: list((tmp_path / "out").glob("*/evaluation.json")))
    assert len(reports) == 1
    result = json.loads(reports[0].read_text())
    assert result["execution"]["reason"] == "startup_failed"
    assert result["independent_acceptance"]["status"] == "not_run"


async def test_evaluation_rejects_output_inside_original_repository(tmp_path: Path) -> None:
    from aster_harness import TaskConfig
    from aster_harness.evaluation import evaluate

    source = tmp_path / "source"
    source.mkdir()
    (source / "value.py").write_text("VALUE = 1\n")
    config = TaskConfig(
        repository=source,
        storage_dir=source / "out",
        image="bad-image",
        goal="fix",
        api_key="key",
        base_url="https://example.invalid/v1",
        model_id="script",
        context_window=4096,
        max_tokens=128,
    )
    with pytest.raises(ValueError):
        await evaluate(config, rule='{"python_ast": {"value.py": "VALUE = 2"}}')
    assert not (source / "out").exists()
