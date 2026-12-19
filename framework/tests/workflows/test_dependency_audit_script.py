"""Behaviour tests for scripts/dependency_audit.py (#550)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from framework.tests.utils.dependency_audit_harness import run_audit

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "dependency_audit.py"
MARKER = "# ci-framework-security-step: dependency-audit"


def assert_crashed_before_any_tool(result) -> None:
    out = result.proc.stdout + result.proc.stderr
    assert result.proc.returncode == 1, out
    assert result.outputs == {"status": "crashed"}, out
    assert "::error" in result.proc.stdout, out
    assert result.calls == [], "no pixi/syft/grype call may happen on bad input"


# --- script shape ------------------------------------------------------------


def test_marker_is_first_nonblank_line_after_docstring():
    text = SCRIPT.read_text(encoding="utf-8")
    first = ast.parse(text).body[0]
    assert isinstance(first, ast.Expr)
    assert isinstance(first.value, ast.Constant), "module docstring expected"
    after = text.splitlines()[first.end_lineno :]
    nonblank = next(line for line in after if line.strip())
    assert nonblank == MARKER


def test_script_text_shape():
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert not text.endswith("\n\n"), "exactly one trailing newline"
    assert "\t" not in text
    assert "${{" not in text


# --- input validation --------------------------------------------------------


@pytest.mark.parametrize("value", ["severe", "HIGH", "high;id", "-high", "none"])
def test_invalid_threshold_rejected(tmp_path, value):
    result = run_audit(tmp_path, SCRIPT, AUDIT_SEVERITY_THRESHOLD=value)
    assert_crashed_before_any_tool(result)
    assert "audit-severity-threshold" in result.proc.stdout


@pytest.mark.parametrize(
    "value",
    ["-x", "/abs", "..", "../x", "a/b", "a;b", "a b", "$(id)", "`id`", "a|b", "x&y"],
)
def test_invalid_scan_env_rejected(tmp_path, value):
    result = run_audit(tmp_path, SCRIPT, AUDIT_SCAN_ENV=value)
    assert_crashed_before_any_tool(result)
    assert "audit-scan-environment" in result.proc.stdout


@pytest.mark.parametrize(
    "value", ["-x", "/tmp", "../up", "a/../b", "a;b", "a b", "$HOME"]
)
def test_invalid_project_dir_rejected(tmp_path, value):
    result = run_audit(tmp_path, SCRIPT, AUDIT_PROJECT_DIR=value)
    assert_crashed_before_any_tool(result)
    assert "project directory" in result.proc.stdout


@pytest.mark.parametrize("value", ["negligible", "low", "medium", "high", "critical"])
def test_valid_thresholds_pass_validation(tmp_path, value):
    assert SCRIPT.is_file(), "script missing: the check below would pass vacuously"
    result = run_audit(tmp_path, SCRIPT, AUDIT_SEVERITY_THRESHOLD=value)
    assert "invalid input" not in result.proc.stdout
