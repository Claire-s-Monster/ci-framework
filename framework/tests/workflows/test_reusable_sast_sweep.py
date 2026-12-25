"""Structure tests for reusable-sast-sweep.yml and its caller template."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from framework.sast import sweep_issues as si

WORKFLOW = Path(".github/workflows/reusable-sast-sweep.yml")
TEMPLATE = Path("templates/github/workflows/sast-sweep-template.yml")


def _load(path: Path) -> dict[Any, Any]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _steps() -> list[dict[str, Any]]:
    jobs = _load(WORKFLOW)["jobs"]
    assert jobs, "no jobs found"
    steps = next(iter(jobs.values()))["steps"]
    assert len(steps) >= 5, "steps not found"
    return steps


def _step(fragment: str) -> dict[str, Any]:
    matches = [s for s in _steps() if fragment in (s.get("run") or "")]
    assert len(matches) == 1, f"expected one step running {fragment!r}"
    return matches[0]


def test_workflow_call_inputs_and_defaults() -> None:
    # PyYAML parses the `on` key as boolean True.
    doc = _load(WORKFLOW)
    inputs = (doc.get("on") or doc[True])["workflow_call"]["inputs"]
    expected = {
        "semgrep-ci-framework-rules": ("boolean", True),
        "semgrep-configs": ("string", "p/python p/security-audit"),
        "label": ("string", "sast-sweep"),
        "max-new-issues": ("number", 20),
        "close-fixed": ("boolean", True),
        "dry-run": ("boolean", False),
    }
    assert set(inputs) == set(expected)
    for name, (kind, default) in expected.items():
        assert inputs[name]["type"] == kind
        assert inputs[name]["default"] == default
    assert "secrets" not in (doc.get("on") or doc[True])["workflow_call"]


def test_job_shape_and_permissions() -> None:
    doc = _load(WORKFLOW)
    job = next(iter(doc["jobs"].values()))
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 30
    assert job["permissions"] == {"contents": "read", "issues": "write"}


def test_sparse_checkout_uses_called_workflow() -> None:
    fetch = [s for s in _steps() if "job.workflow_repository" in str(s.get("with"))]
    assert len(fetch) == 1
    with_ = fetch[0]["with"]
    assert with_["ref"] == "${{ job.workflow_sha }}"
    assert with_["persist-credentials"] is False
    assert "rules/semgrep" in with_["sparse-checkout"]
    assert "framework/sast" in with_["sparse-checkout"]


def test_verify_step_follows_fetch() -> None:
    steps = _steps()
    fetch_i = next(
        i
        for i, s in enumerate(steps)
        if "job.workflow_repository" in str(s.get("with"))
    )
    verify = steps[fetch_i + 1]
    assert verify["name"] == "Verify ci-framework fetch"
    assert ".ci-framework/rules/semgrep" in verify["run"]
    assert ".ci-framework/framework/sast" in verify["run"]
    assert "exit 1" in verify["run"]


_EXPR_RE = re.compile(r"\$\{\{(.*?)\}\}")
_LITERAL_RE = re.compile(r"'([^']*)'")
_PATH_RE = re.compile(r"[A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)+")


def _evaluate(expr: str, context: dict[str, Any]) -> str:
    """Evaluate the `a.b || 'lit'` subset of GitHub expressions; fail on the rest.

    `||` yields the first truthy operand, else the last one, as in Actions.
    Anything outside the subset raises, so the render can never pass vacuously
    on an expression it did not understand.
    """
    values: list[Any] = []
    for operand in (part.strip() for part in expr.split("||")):
        if literal := _LITERAL_RE.fullmatch(operand):
            values.append(literal.group(1))
        elif _PATH_RE.fullmatch(operand):
            node: Any = context
            for key in operand.split("."):
                if not isinstance(node, dict) or key not in node:
                    raise KeyError(f"unknown context {operand!r}")
                node = node[key]
            values.append(node)
        else:
            raise ValueError(f"unsupported expression operand {operand!r}")
    return str(next((v for v in values if v), values[-1]))


def _render(template: str, *, label: str, repository: str = "acme/widgets") -> str:
    context = {"github": {"repository": repository}, "inputs": {"label": label}}
    return _EXPR_RE.sub(lambda m: _evaluate(m.group(1), context), template)


def _group() -> str:
    job = next(iter(_load(WORKFLOW)["jobs"].values()))
    return job["concurrency"]["group"]


def test_sweeps_are_serialised_per_repository_and_label() -> None:
    job = next(iter(_load(WORKFLOW)["jobs"].values()))
    assert job["concurrency"]["cancel-in-progress"] is False
    group = _group()
    # An empty label is normalised to the default by sweep_issues.py, so the
    # lock must normalise it the same way or two sweeps could run at once.
    assert _render(group, label="") == _render(group, label="sast-sweep")
    for label in ("", "sast-sweep", "custom"):
        # The lock key is exactly the label the script will act on.
        assert (
            _render(group, label=label)
            == f"sast-sweep-acme/widgets-{si.resolve_label(label)}"
        )
    assert _render(group, label="custom") != _render(group, label="")
    assert _render(group, label="x", repository="o/r") != _render(group, label="x")


def test_label_default_matches_the_script_default() -> None:
    doc = _load(WORKFLOW)
    inputs = (doc.get("on") or doc[True])["workflow_call"]["inputs"]
    assert inputs["label"]["default"] == si.DEFAULT_LABEL


def test_group_render_self_test_detects_an_unnormalised_label() -> None:
    """The render must tell the bug apart from the fix, or the test is vacuous."""
    bare = "sast-sweep-${{ github.repository }}-${{ inputs.label }}"
    assert _render(bare, label="") != _render(bare, label="sast-sweep")
    fixed = "sast-sweep-${{ github.repository }}-${{ inputs.label || 'sast-sweep' }}"
    assert _render(fixed, label="") == _render(fixed, label="sast-sweep")
    with pytest.raises(ValueError, match="unsupported"):
        _render("${{ format('{0}', inputs.label) }}", label="")
    with pytest.raises(KeyError, match="unknown context"):
        _render("${{ inputs.lable || 'x' }}", label="")


def test_semgrep_failure_fails_the_scan_step() -> None:
    assert "|| test -s" not in _step("semgrep scan")["run"]


def test_caller_checkout_does_not_persist_credentials() -> None:
    first = _steps()[0]
    assert first["uses"].startswith("actions/checkout@")
    assert first["with"]["persist-credentials"] is False


def test_no_run_step_interpolates_inputs() -> None:
    runs = [s["run"] for s in _steps() if "run" in s]
    assert runs
    assert not [r for r in runs if "${{" in r]


def test_semgrep_scan_is_whole_repo_and_does_not_fail_on_findings() -> None:
    run = _step("semgrep scan")
    assert "--json" in run["run"]
    assert "--metrics=off" in run["run"]
    assert "--exclude=.ci-framework" in run["run"]
    assert "--baseline-commit" not in run["run"]
    assert "--error" not in run["run"]
    assert "semgrep ci" not in run["run"]
    assert "SEMGREP_CONFIGS" in run["env"]


def test_script_invoked_isolated() -> None:
    run = _step("sweep_issues.py")
    assert (
        run["run"].strip() == "python3 -I .ci-framework/framework/sast/sweep_issues.py"
    )
    env = run["env"]
    assert env["GITHUB_TOKEN"] == "${{ github.token }}"
    for key in (
        "SWEEP_LABEL",
        "SWEEP_MAX_NEW",
        "SWEEP_CLOSE_FIXED",
        "SWEEP_DRY_RUN",
        "HEAD_SHA",
    ):
        assert key in env
    # The stale-run check compares HEAD_SHA with the head of this ref.
    assert env["HEAD_SHA"] == "${{ github.sha }}"
    assert env["HEAD_REF"] == "${{ github.ref }}"


def test_template_calls_reusable_with_least_privilege() -> None:
    doc = _load(TEMPLATE)
    triggers = doc.get("on") or doc[True]
    assert triggers["schedule"][0]["cron"]
    assert "workflow_dispatch" in triggers
    job = next(iter(doc["jobs"].values()))
    assert job["permissions"] == {"contents": "read", "issues": "write"}
    assert "reusable-sast-sweep.yml@v" in job["uses"]
    assert "# x-release-please-version" in TEMPLATE.read_text(encoding="utf-8")
