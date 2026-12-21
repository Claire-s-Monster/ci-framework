"""Regression tests for #577 (pixi-only dependency audit in reusable-security)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

WORKFLOW = Path(".github/workflows/reusable-security.yml")


def _wf() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def _detect_step() -> dict:
    steps = _wf()["jobs"]["detect-languages"]["steps"]
    return next(s for s in steps if s.get("id") == "detect")


def _detect(tmp_path: Path, files: list[str], languages: str = "") -> dict[str, str]:
    proj = tmp_path / "proj"
    proj.mkdir()
    for name in files:
        (proj / name).write_text("")
    out = tmp_path / "out"
    out.write_text("")
    # Reusable inputs are always exported, even when empty.
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(out),
        "LANGUAGES_INPUT": languages,
    }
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


def test_pyproject_project_runs_dep_audit(tmp_path):
    outputs = _detect(tmp_path, ["pyproject.toml"])
    assert outputs["python"] == "true"
    assert outputs["python_deps"] == "true"


def test_empty_project_skips_dep_audit(tmp_path):
    outputs = _detect(tmp_path, [])
    assert outputs["python"] == "false"
    assert outputs["python_deps"] == "false"


def test_forced_languages_drive_dep_audit(tmp_path):
    assert _detect(tmp_path, ["pixi.toml"], "python")["python_deps"] == "true"
    other = tmp_path / "other"
    other.mkdir()
    assert _detect(other, ["pixi.toml"], "rust")["python_deps"] == "false"


def test_dep_audit_gate_is_exact():
    assert (
        _wf()["jobs"]["python-dep-audit"]["if"]
        == "needs.detect-languages.outputs.python_deps == 'true'"
    )


def test_python_deps_output_wired_and_python_output_unchanged():
    outputs = _wf()["jobs"]["detect-languages"]["outputs"]
    assert outputs["python_deps"] == "${{ steps.detect.outputs.python_deps }}"
    assert outputs["python"] == "${{ steps.detect.outputs.python }}"


def test_other_python_gated_jobs_not_widened():
    jobs = _wf()["jobs"]
    assert (
        jobs["sast-semgrep"]["if"] == "needs.detect-languages.outputs.python == 'true'"
    )
