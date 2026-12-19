"""Both reusable workflows must inline scripts/dependency_audit.py verbatim (#550).

Mirrors the inline/standalone parity approach of test_release_tracking.py
(`_inline_script` vs `SCRIPT.read_bytes()`), parametrised over the workflows.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "dependency_audit.py"
CI = REPO_ROOT / ".github" / "workflows" / "reusable-ci.yml"
SECURITY = REPO_ROOT / ".github" / "workflows" / "reusable-security.yml"

CACHE_SHA = "55cc8345863c7cc4c66a329aec7e433d2d1c52a9"  # pragma: allowlist secret
UPLOAD_SHA = "cf430e030ddbb5b0abf93d22962f4752f3646cd9"  # pragma: allowlist secret
STEP_NAME = "Run dependency audit"

# workflow path -> (expected AUDIT_PROJECT_DIR env value, upload artifact name)
WORKFLOWS = [
    pytest.param(
        CI,
        "${{ inputs.package-path }}",
        "dependency-audit-grype${{ steps.audit.outputs.artifact-suffix }}",
        id="reusable-ci",
    ),
    pytest.param(
        SECURITY,
        ".",
        "dependency-audit-grype-security${{ steps.audit.outputs.artifact-suffix }}",
        id="reusable-security",
    ),
]


def _doc(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def _steps(path: Path) -> list[dict]:
    steps = _doc(path)["jobs"]["python-dep-audit"]["steps"]
    assert steps, "python-dep-audit has no steps"
    return steps


def _audit_step(path: Path) -> dict:
    return next(s for s in _steps(path) if s.get("name") == STEP_NAME)


def _index(path: Path, name: str) -> int:
    names = [s.get("name") for s in _steps(path)]
    assert name in names, f"{name!r} not in {names}"
    return names.index(name)


def test_script_is_not_empty():
    assert SCRIPT.read_text(encoding="utf-8").count("\n") > 100


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_inline_run_matches_script(path, _dir, _artifact):
    assert _audit_step(path)["run"].encode("utf-8") == SCRIPT.read_bytes()


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_audit_step_uses_python_shell(path, _dir, _artifact):
    assert _audit_step(path).get("shell") == "python3 {0}", (
        "a bash run over ~8 KB deadlocks actionlint 1.7.7; keep `python3 {0}`"
    )


@pytest.mark.parametrize(("path", "project_dir", "_artifact"), WORKFLOWS)
def test_audit_step_inputs_only_via_env(path, project_dir, _artifact):
    step = _audit_step(path)
    assert "${{" not in step["run"]
    assert step["env"] == {
        "AUDIT_PROJECT_DIR": project_dir,
        "AUDIT_SCAN_ENV": "${{ inputs.audit-scan-environment }}",
        "AUDIT_SEVERITY_THRESHOLD": "${{ inputs.audit-severity-threshold }}",
        "AUDIT_TASK": "${{ inputs.audit-task }}",
        "PIXI_ENV": "${{ inputs.pixi-environment }}",
        "PIXI_VER": "${{ inputs.pixi-version }}",
    }


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_audit_step_flags(path, _dir, _artifact):
    step = _audit_step(path)
    assert step["id"] == "audit"
    assert step["continue-on-error"] is True
    assert "working-directory" not in step, "the project dir reaches the script via env"


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_no_install_dependencies_step(path, _dir, _artifact):
    assert "Install Dependencies" not in [s.get("name") for s in _steps(path)]


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_grype_db_cache_restore_and_save(path, _dir, _artifact):
    steps = _steps(path)
    date = steps[_index(path, "Compute grype DB cache key")]
    restore = steps[_index(path, "Restore grype vulnerability DB cache")]
    save = steps[_index(path, "Save grype vulnerability DB cache")]
    assert date["id"] == "grype-db-date"
    assert "date -u +%Y-%m-%d" in date["run"]
    key = "grype-db-${{ runner.os }}-${{ steps.grype-db-date.outputs.date }}"
    assert restore["uses"] == f"actions/cache/restore@{CACHE_SHA}"
    assert save["uses"] == f"actions/cache/save@{CACHE_SHA}"
    assert restore["id"] == "grype-db-cache"
    assert restore["with"]["path"] == "~/.cache/grype/db"
    assert restore["with"]["key"] == key
    assert restore["with"]["restore-keys"].strip() == "grype-db-${{ runner.os }}-"
    assert save["with"] == {"path": "~/.cache/grype/db", "key": key}
    assert save["if"] == "always() && steps.grype-db-cache.outputs.cache-hit != 'true'"
    assert restore["continue-on-error"] is True
    assert save["continue-on-error"] is True
    audit = _index(path, STEP_NAME)
    assert (
        _index(path, "Compute grype DB cache key")
        < _index(path, "Restore grype vulnerability DB cache")
        < audit
        < _index(path, "Save grype vulnerability DB cache")
    )
    text = path.read_text(encoding="utf-8")
    assert f"actions/cache/restore@{CACHE_SHA}  # v6" in text
    assert f"actions/cache/save@{CACHE_SHA}  # v6" in text


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_workflow_declares_new_inputs(path, _dir, _artifact):
    doc = _doc(path)
    inputs = (doc.get("on") or doc.get(True))["workflow_call"]["inputs"]
    for name, default in (
        ("audit-scan-environment", "default"),
        ("audit-severity-threshold", "high"),
    ):
        declared = inputs[name]
        assert declared["type"] == "string"
        assert declared["required"] is False
        assert declared["default"] == default
        assert declared["description"].strip()


@pytest.mark.parametrize(("path", "_dir", "artifact"), WORKFLOWS)
def test_grype_report_is_uploaded(path, _dir, artifact):
    upload = _steps(path)[_index(path, "Upload grype report")]
    assert upload["uses"] == f"actions/upload-artifact@{UPLOAD_SHA}"
    assert upload["if"] == "always() && steps.audit.outputs.grype-json != ''"
    assert upload["with"]["name"] == artifact
    assert upload["with"]["path"] == "${{ steps.audit.outputs.grype-json }}"
    assert _index(path, STEP_NAME) < _index(path, "Upload grype report")


@pytest.mark.parametrize(("path", "_dir", "_artifact"), WORKFLOWS)
def test_failure_gates_unchanged(path, _dir, _artifact):
    steps = _steps(path)
    gate = steps[_index(path, "Fail on CVEs")]
    assert gate["if"] == (
        "inputs.fail-on-cve && steps.audit.outcome == 'failure'"
        " && steps.audit.outputs.status != 'missing-tool'"
        " && steps.audit.outputs.status != 'crashed'"
    )
    crash = steps[_index(path, "Fail on audit tool crash")]
    assert crash["if"] == "steps.audit.outputs.status == 'crashed'"


def test_security_workflow_has_no_package_path_input():
    """The asymmetry is deliberate: reusable-security scans the repo root."""
    inputs = (_doc(SECURITY).get("on") or _doc(SECURITY).get(True))["workflow_call"][
        "inputs"
    ]
    assert "package-path" not in inputs
    assert _audit_step(SECURITY)["env"]["AUDIT_PROJECT_DIR"] == "."
