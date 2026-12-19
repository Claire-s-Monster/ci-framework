"""Behaviour tests for scripts/dependency_audit.py (#550)."""

from __future__ import annotations

import ast
import json
import tomllib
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
    assert result.proc.returncode == 0, result.proc.stdout + result.proc.stderr
    assert result.outputs["status"] == "ok"
    assert "invalid input" not in result.proc.stdout


# --- built-in scan -----------------------------------------------------------


def scan_calls(result, sbom_name="sbom.syft.json", report_name="grype-results.json"):
    work = result.runner / "dependency-audit"
    return work / sbom_name, work / report_name


def test_ok_runs_install_syft_grype_in_order(tmp_path):
    result = run_audit(tmp_path, SCRIPT)
    out = result.proc.stdout + result.proc.stderr
    assert result.proc.returncode == 0, out
    assert result.outputs["status"] == "ok"
    sbom, report = scan_calls(result)
    env_dir = result.project / ".pixi" / "envs" / "default"
    manifest = result.project / "pyproject.toml"
    syft_args = f"scan dir:{env_dir} -o syft-json={sbom}"
    grype_args = f"sbom:{sbom} --fail-on high -o json --file {report}"
    assert result.calls == [
        f"pixi install --manifest-path {manifest} -e default",
        f"pixi exec -s syft>=1.57 syft {syft_args}",
        f"syft {syft_args}",
        f"pixi exec -s grype>=0.122 grype {grype_args}",
        f"grype {grype_args}",
    ]


def test_findings_exit_code_2_maps_to_findings(tmp_path):
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2")
    assert result.proc.returncode == 2
    assert result.outputs["status"] == "findings"


@pytest.mark.parametrize("rc", ["1", "100", "137"])
def test_other_grype_exit_codes_are_crashed(tmp_path, rc):
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC=rc)
    assert result.proc.returncode == 1
    assert result.outputs["status"] == "crashed"
    assert "::error" in result.proc.stdout
    assert f"grype failed (rc={rc})" in result.proc.stdout


def test_install_failure_is_crashed_and_stops(tmp_path):
    result = run_audit(tmp_path, SCRIPT, FAKE_INSTALL_RC="1")
    assert result.outputs["status"] == "crashed"
    assert len(result.calls) == 1, result.calls


def test_lock_schema_hint_is_printed(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        files={"pixi.lock": "version: 7\nenvironments: {}\n"},
        FAKE_INSTALL_RC="1",
        FAKE_INSTALL_OUT="Error: lock file version 7 is not supported",
        PIXI_VER="v0.60.0",
    )
    assert result.outputs["status"] == "crashed"
    assert (
        "::error title=pixi lock schema unsupported::pixi.lock uses lock-file "
        "schema v7, which the pinned pixi CLI (v0.60.0) cannot read."
    ) in result.proc.stdout
    assert "schema v7 requires pixi >= v0.68.0" in result.proc.stdout


def test_missing_env_dir_is_crashed_and_names_detached_environments(tmp_path):
    result = run_audit(tmp_path, SCRIPT, env_dirs=())
    assert result.outputs["status"] == "crashed"
    assert "detached-environments" in result.proc.stdout
    assert "'default'" in result.proc.stdout
    assert len(result.calls) == 1, "syft must never run on a missing env"


def test_empty_env_dir_is_crashed(tmp_path):
    result = run_audit(tmp_path, SCRIPT, env_dirs=(), empty_env_dirs=("default",))
    assert result.outputs["status"] == "crashed"
    assert len(result.calls) == 1


def test_missing_manifest_is_crashed(tmp_path):
    result = run_audit(tmp_path, SCRIPT, manifest=None)
    assert result.outputs["status"] == "crashed"
    assert result.calls == []
    assert "no pixi.toml or pyproject.toml found in" in result.proc.stdout


def test_pixi_toml_is_preferred_over_pyproject(tmp_path):
    result = run_audit(tmp_path, SCRIPT, files={"pixi.toml": ""})
    assert result.calls[0].startswith(
        f"pixi install --manifest-path {result.project / 'pixi.toml'} "
    )


def test_syft_failure_is_crashed_and_skips_grype(tmp_path):
    result = run_audit(tmp_path, SCRIPT, FAKE_SYFT_RC="1")
    assert result.outputs["status"] == "crashed"
    assert "syft failed or wrote no SBOM (rc=1)" in result.proc.stdout
    assert not any(c.startswith("grype ") for c in result.calls)


def test_empty_sbom_is_crashed(tmp_path):
    result = run_audit(tmp_path, SCRIPT, FAKE_SYFT_EMPTY="1")
    assert result.outputs["status"] == "crashed"
    assert "syft failed or wrote no SBOM (rc=0)" in result.proc.stdout
    assert not any(c.startswith("grype ") for c in result.calls)


# --- step summary and report output -----------------------------------------


def _match(vuln_id, severity, package="libfoo", version="1.0", fixed=None):
    return {
        "vulnerability": {
            "id": vuln_id,
            "severity": severity,
            "fix": {"versions": fixed or [], "state": "fixed" if fixed else "unknown"},
        },
        "artifact": {"name": package, "version": version, "type": "conda"},
    }


def _report(tmp_path, matches) -> Path:
    path = tmp_path / "grype-input.json"
    path.write_text(json.dumps({"matches": matches}), encoding="utf-8")
    return path


def _rows(summary: str) -> list[str]:
    return [line for line in summary.splitlines() if line.startswith("| CVE-")]


def test_summary_lists_matches_at_or_above_threshold_sorted(tmp_path):
    report = _report(
        tmp_path,
        [
            _match("CVE-1", "High", fixed=["1.2.4"]),
            _match("CVE-2", "Critical"),
            _match("CVE-3", "Low"),
            _match("CVE-4", "Unknown"),
        ],
    )
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2", FAKE_GRYPE_JSON=str(report))
    assert result.outputs["status"] == "findings"
    assert "| ID | Package | Version | Severity | Fixed in |" in result.summary
    assert _rows(result.summary) == [
        "| CVE-2 | libfoo | 1.0 | Critical | - |",
        "| CVE-1 | libfoo | 1.0 | High | 1.2.4 |",
    ]
    assert "2 vulnerabilities at or above `high`" in result.summary


def test_summary_caps_rows_at_fifty(tmp_path):
    report = _report(tmp_path, [_match(f"CVE-{i:04d}", "High") for i in range(60)])
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2", FAKE_GRYPE_JSON=str(report))
    assert len(_rows(result.summary)) == 50
    assert "showing the first 50 of 60" in result.summary


def test_summary_escapes_pipes(tmp_path):
    report = _report(tmp_path, [_match("CVE-1", "High", package="a|b")])
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2", FAKE_GRYPE_JSON=str(report))
    assert _rows(result.summary) == ["| CVE-1 | a\\|b | 1.0 | High | - |"]


def test_summary_missing_keys_render_fallbacks(tmp_path):
    report = _report(
        tmp_path,
        [
            {"vulnerability": {"severity": "High"}},
            {"vulnerability": {"id": "CVE-9"}},
        ],
    )
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2", FAKE_GRYPE_JSON=str(report))
    rows = [line for line in result.summary.splitlines() if line.startswith("| ?")]
    assert rows == ["| ? | ? | ? | High | - |"]
    assert "CVE-9" not in result.summary  # no severity -> Unknown -> below threshold


def test_summary_escapes_html_and_backticks(tmp_path):
    report = _report(tmp_path, [_match("CVE-1", "High", package="<script>`x`")])
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2", FAKE_GRYPE_JSON=str(report))
    assert _rows(result.summary) == ["| CVE-1 | &lt;script>'x' | 1.0 | High | - |"]
    assert "<script>" not in result.summary


def test_summary_escapes_markdown_links_and_images(tmp_path):
    report = _report(
        tmp_path, [_match("CVE-1", "High", package="![x](http://e/a.png)")]
    )
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_RC="2", FAKE_GRYPE_JSON=str(report))
    assert _rows(result.summary) == [
        "| CVE-1 | \\!\\[x\\](http://e/a.png) | 1.0 | High | - |"
    ]
    assert "![" not in result.summary


def test_summary_without_matches(tmp_path):
    result = run_audit(tmp_path, SCRIPT)
    assert "No vulnerabilities at or above `high`." in result.summary
    assert _rows(result.summary) == []


def test_unreadable_report_json_is_crashed(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_JSON=str(bad))
    assert result.outputs["status"] == "crashed"
    assert result.proc.returncode == 1
    assert "is not readable JSON" in result.proc.stdout


def test_report_path_is_exposed_as_output(tmp_path):
    result = run_audit(tmp_path, SCRIPT)
    path = Path(result.outputs["grype-json"])
    assert path == result.runner / "dependency-audit" / "grype-results.json"
    assert path.is_file()


@pytest.mark.parametrize(
    ("project", "suffix"), [("pkg/sub", "-pkg-sub"), (".", ""), ("pkg", "-pkg")]
)
def test_artifact_suffix_output_is_unique_per_project_dir(tmp_path, project, suffix):
    """Per-package callers upload distinct artifact names (no v4 name collision)."""
    result = run_audit(tmp_path, SCRIPT, project=project)
    assert result.outputs["status"] == "ok", result.proc.stdout
    assert result.outputs["artifact-suffix"] == suffix


def test_empty_grype_report_is_crashed(tmp_path):
    result = run_audit(tmp_path, SCRIPT, FAKE_GRYPE_EMPTY="1")
    assert result.outputs["status"] == "crashed"
    assert "grype wrote no report (rc=0)" in result.proc.stdout


def test_stale_sbom_is_removed_not_trusted(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        runner_files={"dependency-audit/sbom.syft.json": "stale"},
        FAKE_SYFT_EMPTY="1",
    )
    assert result.outputs["status"] == "crashed"
    assert "syft failed or wrote no SBOM (rc=0)" in result.proc.stdout
    sbom, _ = scan_calls(result)
    assert not sbom.exists(), "stale SBOM must be removed, not trusted"
    assert not any(c.startswith("grype ") for c in result.calls)


def test_stale_report_is_removed_not_trusted(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        runner_files={"dependency-audit/grype-results.json": '{"matches": []}'},
        FAKE_GRYPE_EMPTY="1",
    )
    assert result.outputs["status"] == "crashed"
    assert "grype wrote no report (rc=0)" in result.proc.stdout
    _, report = scan_calls(result)
    assert not report.exists(), "stale report must be removed, not trusted"


def test_grype_config_passed_only_when_present(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    with_cfg = run_audit(tmp_path / "a", SCRIPT, files={".grype.yaml": "ignore: []\n"})
    grype_line = next(c for c in with_cfg.calls if c.startswith("grype "))
    assert grype_line.endswith(f"--config {with_cfg.project / '.grype.yaml'}")
    without = run_audit(tmp_path / "b", SCRIPT)
    assert "--config" not in " ".join(without.calls)


def test_tool_version_specs_match_the_pyproject_audit_feature():
    """The inline matchspecs must track pyproject.toml's audit feature (128-129)."""
    deps = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "tool"
    ]["pixi"]["feature"]["audit"]["dependencies"]
    text = SCRIPT.read_text(encoding="utf-8")
    assert f'SYFT_SPEC = "syft{deps["syft"]}"' in text
    assert f'GRYPE_SPEC = "grype{deps["grype"]}"' in text


def test_threshold_reaches_grype(tmp_path):
    result = run_audit(tmp_path, SCRIPT, AUDIT_SEVERITY_THRESHOLD="critical")
    assert any("--fail-on critical" in c for c in result.calls)


def test_scan_env_selects_install_and_dir(tmp_path):
    result = run_audit(tmp_path, SCRIPT, env_dirs=("prod",), AUDIT_SCAN_ENV="prod")
    assert result.outputs["status"] == "ok"
    assert result.calls[0].endswith(" -e prod")
    assert f"dir:{result.project / '.pixi' / 'envs' / 'prod'}" in result.calls[1]


# --- legacy audit-task path --------------------------------------------------

LEGACY = {"AUDIT_TASK": "custom-audit", "FAKE_TASKS": "custom-audit"}


@pytest.mark.parametrize(
    ("mode", "rc", "status"),
    [
        ("crash", 1, "crashed"),
        ("marker", 1, "crashed"),
        ("sig139", 139, "crashed"),
        ("sig137", 137, "crashed"),
        ("vuln", 1, "findings"),
        ("missing", 0, "missing-tool"),
        ("ok", 0, "ok"),
    ],
)
def test_legacy_status_mapping(tmp_path, mode, rc, status):
    result = run_audit(tmp_path, SCRIPT, FAKE_MODE=mode, **LEGACY)
    out = result.proc.stdout + result.proc.stderr
    assert result.proc.returncode == rc, out
    assert result.outputs["status"] == status, out
    assert not any(c.split()[0] in ("syft", "grype") for c in result.calls)
    if status == "crashed":
        assert "::error title=Dependency audit tool crashed::" in result.proc.stdout
        assert "crashed" in result.summary
    elif status == "missing-tool":
        assert "::warning title=Audit tool missing::" in result.proc.stdout
        assert result.summary == ""
    else:
        assert "crashed" not in result.proc.stdout
        assert result.summary == ""
    if mode == "crash":
        assert "Traceback (most recent call last)" in result.proc.stdout
    if mode == "marker":
        assert "AUDIT_TOOL_ERROR: grype rc=1" in result.proc.stdout
        assert "Traceback" not in result.proc.stdout
    if mode in ("sig139", "sig137"):
        assert "Traceback" not in result.proc.stdout


def test_legacy_task_runs_in_project_dir_with_selected_env(tmp_path):
    result = run_audit(tmp_path, SCRIPT, FAKE_MODE="ok", PIXI_ENV="qa", **LEGACY)
    manifest = result.project / "pyproject.toml"
    assert result.calls == [
        f"pixi install --manifest-path {manifest} -e qa",
        "pixi task list -e qa",
        "pixi run -e qa custom-audit",
        f"cwd={result.project}",
    ]


def test_legacy_task_name_match_is_exact_not_substring(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        FAKE_MODE="ok",
        AUDIT_TASK="audit-task-x",
        FAKE_TASKS="audit-task-x-extra",
    )
    assert result.outputs["status"] == "crashed"
    assert "audit-task-x" in result.proc.stdout
    assert "is not defined in pixi environment" in result.proc.stdout
    assert not any(c.startswith("pixi run") for c in result.calls)


def test_legacy_explicit_missing_task_is_error_and_crashed(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        FAKE_MODE="ok",
        AUDIT_TASK="custom-audit",
        FAKE_TASKS="safety-check",
    )
    assert result.proc.returncode == 1
    assert result.outputs["status"] == "crashed"
    assert "::error" in result.proc.stdout
    assert "custom-audit" in result.proc.stdout
    assert "is not defined in pixi environment" in result.proc.stdout
    assert not any(c.startswith("pixi run") for c in result.calls), "no fallback"


def test_legacy_failing_task_listing_is_crashed_not_reported_undefined(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        FAKE_MODE="ok",
        AUDIT_TASK="custom-audit",
        FAKE_TASKS="custom-audit",
        FAKE_TASKS_RC="3",
    )
    assert result.proc.returncode == 1
    assert result.outputs["status"] == "crashed"
    assert "pixi task listing failed (exit 3)" in result.proc.stdout
    assert "is not defined" not in result.proc.stdout
    assert not any(c.startswith("pixi run") for c in result.calls)


def test_legacy_task_found_in_comma_separated_listing(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        FAKE_MODE="ok",
        AUDIT_TASK="custom-audit",
        FAKE_TASKS="alpha, custom-audit, beta",
    )
    assert result.outputs["status"] == "ok"


@pytest.mark.parametrize("task", ["", "vuln-scan"])
def test_default_task_uses_builtin_scan(tmp_path, task):
    result = run_audit(tmp_path, SCRIPT, AUDIT_TASK=task)
    assert result.outputs["status"] == "ok"
    assert any(c.startswith("syft scan") for c in result.calls)
    assert not any(c.startswith("pixi task") for c in result.calls)


@pytest.mark.parametrize("task", ["-x", "a;b", "a b"])
def test_invalid_task_name_rejected(tmp_path, task):
    result = run_audit(tmp_path, SCRIPT, AUDIT_TASK=task)
    assert_crashed_before_any_tool(result)
    assert "audit-task" in result.proc.stdout


def test_invalid_pixi_env_rejected_on_legacy_path(tmp_path):
    result = run_audit(tmp_path, SCRIPT, PIXI_ENV="-e x", **LEGACY)
    assert_crashed_before_any_tool(result)
    assert "pixi-environment" in result.proc.stdout


def test_legacy_lock_schema_hint(tmp_path):
    result = run_audit(
        tmp_path,
        SCRIPT,
        files={"pixi.lock": "version: 7\n"},
        FAKE_INSTALL_RC="1",
        FAKE_INSTALL_OUT="Error: Lock file version mismatch",
        **LEGACY,
    )
    assert result.outputs["status"] == "crashed"
    assert "::error title=pixi lock schema unsupported::" in result.proc.stdout
