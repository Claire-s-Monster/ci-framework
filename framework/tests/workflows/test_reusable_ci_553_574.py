"""Regression tests for #553 (postgres image mirror) and #574 (pixi-only audit)."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import yaml

WORKFLOW = Path(".github/workflows/reusable-ci.yml")
ECR_POSTGRES = "public.ecr.aws/docker/library/postgres:16"


def _wf() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _on() -> dict:
    wf = _wf()
    return (wf.get("on") or wf[True])["workflow_call"]


def test_postgres_image_input_defaults_to_non_docker_hub_mirror():
    spec = _on()["inputs"]["postgres-image"]
    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == ECR_POSTGRES


def test_postgres_service_uses_input_with_empty_fallback():
    image = _wf()["jobs"]["test-postgres"]["services"]["postgres"]["image"]
    # Inputs are exported even when empty, so the expression must fall back.
    assert "inputs.postgres-image" in image
    assert f"|| '{ECR_POSTGRES}'" in image
    assert not re.fullmatch(r"postgres:\d+", image)


def _detect_step() -> dict:
    steps = _wf()["jobs"]["detect-changes"]["steps"]
    return next(s for s in steps if s.get("id") == "detect")


def _detect(tmp_path: Path, files: list[str]) -> dict[str, str]:
    proj = tmp_path / "proj"
    proj.mkdir()
    for name in files:
        (proj / name).write_text("")
    out = tmp_path / "out"
    out.write_text("")
    env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out)}
    subprocess.run(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-eo",
            "pipefail",
            "-c",
            _detect_step()["run"],
        ],
        cwd=proj,
        env=env,
        check=True,
        capture_output=True,
    )
    return dict(
        line.split("=", 1) for line in out.read_text().splitlines() if "=" in line
    )


def test_pixi_only_project_runs_dep_audit(tmp_path):
    outputs = _detect(tmp_path, ["pixi.toml"])
    assert outputs["python"] == "false"
    assert outputs["python_deps"] == "true"


def test_project_without_python_deps_skips_dep_audit(tmp_path):
    assert _detect(tmp_path, ["README.md"])["python_deps"] == "false"


def test_pyproject_project_runs_dep_audit(tmp_path):
    outputs = _detect(tmp_path, ["pyproject.toml"])
    assert outputs["python"] == "true"
    assert outputs["python_deps"] == "true"


def test_dep_audit_gate_and_output_wired():
    jobs = _wf()["jobs"]
    assert (
        jobs["detect-changes"]["outputs"]["python_deps"]
        == "${{ steps.detect.outputs.python_deps }}"
    )
    assert _detect_step()["id"] == "detect"
    assert (
        jobs["python-dep-audit"]["if"]
        == "needs.detect-changes.outputs.python_deps == 'true'"
    )
