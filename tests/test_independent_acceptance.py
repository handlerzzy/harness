from pathlib import Path

from aster_harness.independent_acceptance import accept_patch


def test_missing_and_invalid_patch_never_pass(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "value.py").write_text("VALUE = 1\n")
    missing = accept_patch(baseline, None, "assert False", "sha256:" + "0" * 64)
    assert missing.status == "not_run"
    patch = tmp_path / "invalid.patch"
    patch.write_text("invalid patch")
    invalid = accept_patch(baseline, patch, "assert True", "sha256:" + "0" * 64)
    assert invalid.status == "failed"
    assert invalid.reason == "patch_not_applicable"
    assert (baseline / "value.py").read_text() == "VALUE = 1\n"


def test_rules_are_separate_from_repository_tests(tmp_path: Path) -> None:
    import os

    import pytest

    image = os.environ.get("TASK_DOCKER_IMAGE")
    if not image:
        pytest.skip("TASK_DOCKER_IMAGE required")
    baseline = tmp_path / "baseline"
    baseline.mkdir()
    (baseline / "value.py").write_text("VALUE = 1\n")
    (baseline / "test_value.py").write_text("assert False\n")
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
        "diff --git a/test_value.py b/test_value.py\n--- a/test_value.py\n+++ b/test_value.py\n@@ -1 +1 @@\n-assert False\n+assert True\n"
    )
    rule = '{"python_ast": {"value.py": "VALUE = 2", "test_value.py": "assert False"}}'
    assert accept_patch(baseline, patch, rule, image).status == "failed"
    patch.write_text(
        "diff --git a/value.py b/value.py\n--- a/value.py\n+++ b/value.py\n@@ -1 +1 @@\n-VALUE = 1\n+VALUE = 2\n"
    )
    assert accept_patch(baseline, patch, rule, image).status == "passed"
    assert (baseline / "value.py").read_text() == "VALUE = 1\n"
