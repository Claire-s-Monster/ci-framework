"""Guard and behaviour tests for .github/workflows/branch-policy.yml.

The head repository must equal the base repository, otherwise a fork PR whose
branch is named `development` passes the allowlist. The real `run:` script is
executed with bash for each case.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "branch-policy.yml"
JOB_NAME = "🔒 Validate PR Source"
BASE = "Claire-s-Monster/ci-framework"


def load() -> dict[Any, Any]:
    assert WORKFLOW.is_file(), f"{WORKFLOW} not found"
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def trigger(workflow: dict[Any, Any]) -> dict[str, Any]:
    # PyYAML parses the bare key `on` as boolean True.
    on = workflow["on"] if "on" in workflow else workflow[True]
    assert isinstance(on, dict)
    return on


def source_step() -> dict[str, Any]:
    steps = load()["jobs"]["check-source-branch"]["steps"]
    found = [s for s in steps if s.get("name") == "Check source branch"]
    assert len(found) == 1, "Check source branch step not located"
    assert found[0].get("run"), "step has no run script"
    return found[0]


def test_job_name_unchanged() -> None:
    assert load()["jobs"]["check-source-branch"]["name"] == JOB_NAME


def test_trigger_is_pull_request_not_target() -> None:
    on = trigger(load())
    assert "pull_request" in on
    assert "pull_request_target" not in on
    assert on["pull_request"]["branches"] == ["main"]
    # `edited` re-runs the check when a PR is retargeted to main.
    assert {"opened", "synchronize", "reopened", "edited"} <= set(
        on["pull_request"]["types"]
    )


def test_permissions_read_only() -> None:
    assert load()["permissions"] == {"contents": "read"}


def test_head_repo_env_maps_to_head_repo_full_name() -> None:
    env = source_step()["env"]
    assert env["HEAD_REPO"] == "${{ github.event.pull_request.head.repo.full_name }}"
    assert env["BASE_REPO"] == "${{ github.repository }}"


def test_no_expression_interpolated_in_any_run_script() -> None:
    workflow = load()
    scripts = [
        step["run"]
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if "run" in step
    ]
    assert scripts, "no run scripts found; guard would be vacuous"
    assert all("${{" not in script for script in scripts)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")
@pytest.mark.parametrize(
    ("head_ref", "head_repo", "passes"),
    [
        ("development", BASE, True),
        ("development", "attacker/ci-framework", False),
        ("release/1.0", "attacker/ci-framework", False),
        ("feature/x", BASE, False),
        ("release-please--branches--main", BASE, True),
    ],
)
def test_script_behaviour(head_ref: str, head_repo: str, passes: bool) -> None:
    result = subprocess.run(  # noqa: S603
        ["bash", "-e", "-c", source_step()["run"]],  # noqa: S607
        env={
            "PATH": "/usr/bin:/bin",
            "HEAD_REF": head_ref,
            "HEAD_REPO": head_repo,
            "BASE_REPO": BASE,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is passes, result.stdout + result.stderr
    if head_repo != BASE:
        assert "::error::" in result.stdout
