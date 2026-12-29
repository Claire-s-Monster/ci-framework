"""Guard for #557: security-scan must not expand expressions in code bodies.

The runner substitutes `${{ }}` text before bash, Python or JS parses it, so a
crafted input can break out of the surrounding string and run code. Inputs must
reach `run:` bodies and github-script `script:` bodies through `env:` instead.

Walk-the-tree guards can pass vacuously, so the collector and detector are
exercised on synthetic documents and the real walk asserts it saw code bodies.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
ACTION = REPO_ROOT / "actions" / "security-scan" / "action.yml"
EXPR_RE = re.compile(r"\$\{\{.*?\}\}", re.DOTALL)

SCAN_ENV_KEYS = {
    "SECURITY_LEVEL",
    "TIMEOUT",
    "PARALLEL",
    "PROJECT_DIR",
    "CONFIG_FILE",
    "FAIL_FAST",
    "REPORTS_DIR",
    "PIXI_ENVIRONMENT",
    "ENABLE_SAFETY",
    "ENABLE_BANDIT",
    "ENABLE_GRYPE",
    "ENABLE_PIP_AUDIT",
    "ENABLE_SEMGREP",
    "ENABLE_TRIVY",
    "SARIF_UPLOAD",
    "SBOM_GENERATION",
}
INSTALL_ENV_KEYS = {"ENABLE_TRIVY", "ENABLE_SEMGREP"}

SCAN_ENV_EXPECTED = {
    "SECURITY_LEVEL": "${{ inputs.security-level }}",
    "TIMEOUT": "${{ inputs.timeout }}",
    "PARALLEL": "${{ inputs.parallel }}",
    "PROJECT_DIR": "${{ inputs.project-dir }}",
    "CONFIG_FILE": "${{ inputs.config-file }}",
    "FAIL_FAST": "${{ inputs.fail-fast }}",
    "REPORTS_DIR": "${{ inputs.reports-dir }}",
    "PIXI_ENVIRONMENT": "${{ inputs.pixi-environment }}",
    "ENABLE_SAFETY": "${{ inputs.enable-safety }}",
    "ENABLE_BANDIT": "${{ inputs.enable-bandit }}",
    "ENABLE_GRYPE": "${{ inputs.enable-grype }}",
    "ENABLE_PIP_AUDIT": "${{ inputs.enable-pip-audit }}",
    "ENABLE_SEMGREP": "${{ inputs.enable-semgrep }}",
    "ENABLE_TRIVY": "${{ inputs.enable-trivy }}",
    "SARIF_UPLOAD": "${{ inputs.sarif-upload }}",
    "SBOM_GENERATION": "${{ inputs.sbom-generation }}",
}
INSTALL_ENV_EXPECTED = {
    "ENABLE_TRIVY": "${{ inputs.enable-trivy }}",
    "ENABLE_SEMGREP": "${{ inputs.enable-semgrep }}",
}
COMMENT_ENV_EXPECTED = {
    "SECURITY_LEVEL": "${{ inputs.security-level }}",
    "SARIF_UPLOAD": "${{ inputs.sarif-upload }}",
    "SBOM_GENERATION": "${{ inputs.sbom-generation }}",
    "SCAN_SUCCESS": "${{ steps.security-scan.outputs.success }}",
    "SCAN_EXECUTION_TIME": "${{ steps.security-scan.outputs.execution-time }}",
    "SCAN_VULNERABILITIES_FOUND": "${{ steps.security-scan.outputs.vulnerabilities-found }}",
    "SCAN_CRITICAL_VULNERABILITIES": "${{ steps.security-scan.outputs.critical-vulnerabilities }}",
    "SCAN_HIGH_VULNERABILITIES": "${{ steps.security-scan.outputs.high-vulnerabilities }}",
    "SCAN_MEDIUM_VULNERABILITIES": "${{ steps.security-scan.outputs.medium-vulnerabilities }}",
    "SCAN_LOW_VULNERABILITIES": "${{ steps.security-scan.outputs.low-vulnerabilities }}",
    "SCAN_TOOLS_EXECUTED": "${{ steps.security-scan.outputs.tools-executed }}",
    "SCAN_FAILED_TOOLS": "${{ steps.security-scan.outputs.failed-tools }}",
    "SCAN_FAILURE_REASON": "${{ steps.security-scan.outputs.failure-reason }}",
}


def collect_code_bodies(doc: dict) -> list[tuple[str, str, str]]:
    """Return (step name, kind, body) for every `run` and `with.script`."""
    bodies: list[tuple[str, str, str]] = []
    for index, step in enumerate(doc["runs"]["steps"]):
        name = step.get("name", f"<step {index}>")
        run = step.get("run")
        if isinstance(run, str):
            bodies.append((name, "run", run))
        script = (step.get("with") or {}).get("script")
        if isinstance(script, str):
            bodies.append((name, "script", script))
    return bodies


def find_interpolations(doc: dict) -> list[str]:
    found = []
    for name, kind, body in collect_code_bodies(doc):
        for match in EXPR_RE.finditer(body):
            found.append(f"{name} [{kind}]: {match.group(0)}")
    return found


def step_named(doc: dict, name: str) -> dict:
    for step in doc["runs"]["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"step {name!r} not found")


@pytest.fixture(scope="module")
def action() -> dict:
    doc = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def test_detector_self_test():
    dirty = {
        "runs": {
            "steps": [
                {"name": "r", "run": 'echo "${{ inputs.x }}"'},
                {
                    "name": "s",
                    "uses": "a/b@1",
                    "with": {"script": "const a = '${{ inputs.y }}';"},
                },
            ]
        }
    }
    clean = {
        "runs": {
            "steps": [
                {"name": "r", "run": 'echo "$X"', "env": {"X": "${{ inputs.x }}"}},
                {
                    "name": "s",
                    "with": {"script": "const a = process.env.Y;", "token": "${{ t }}"},
                },
            ]
        }
    }
    flagged = find_interpolations(dirty)
    assert len(flagged) == 2
    assert any(f.startswith("r [run]") for f in flagged)
    assert any(f.startswith("s [script]") for f in flagged)
    assert find_interpolations(clean) == []
    assert len(collect_code_bodies(clean)) == 2


def test_collector_sees_real_code_bodies(action):
    kinds = {kind for _, kind, _ in collect_code_bodies(action)}
    assert kinds == {"run", "script"}


def test_collector_returns_every_body_synthetic():
    doc = {
        "runs": {
            "steps": [
                {"name": "a", "run": "echo a"},
                {"name": "b", "run": "echo b"},
                {"name": "c", "with": {"script": "1"}},
                {"name": "d", "with": {"script": "2"}},
                {"name": "e", "uses": "x/y@1"},
            ]
        }
    }
    assert [(n, k) for n, k, _ in collect_code_bodies(doc)] == [
        ("a", "run"),
        ("b", "run"),
        ("c", "script"),
        ("d", "script"),
    ]


def test_collector_returns_every_real_body(action):
    # Independent of collect_code_bodies: count the steps that carry code, so
    # a collector that stops at the first run/script body fails here.
    steps = action["runs"]["steps"]
    run_names = [s.get("name") for s in steps if isinstance(s.get("run"), str)]
    script_names = [
        s.get("name")
        for s in steps
        if isinstance(s.get("with"), dict) and isinstance(s["with"].get("script"), str)
    ]
    assert len(run_names) >= 4
    assert len(script_names) >= 1
    got = collect_code_bodies(action)
    assert [n for n, k, _ in got if k == "run"] == run_names
    assert [n for n, k, _ in got if k == "script"] == script_names
    assert len(got) == len(run_names) + len(script_names)


def test_no_expression_in_run_or_script_bodies(action):
    assert find_interpolations(action) == []


def test_scan_step_env_has_all_inputs(action):
    step = step_named(action, "Execute Security Scans")
    assert set(step["env"]) == SCAN_ENV_KEYS
    assert step["env"] == SCAN_ENV_EXPECTED


def test_install_step_env(action):
    step = step_named(action, "Install Security Tools")
    assert set(step["env"]) == INSTALL_ENV_KEYS
    assert step["env"] == INSTALL_ENV_EXPECTED


def test_comment_step_env_wired(action):
    step = step_named(action, "Comment PR with Security Results")
    assert step["env"] == COMMENT_ENV_EXPECTED
    assert "process.env." in step["with"]["script"]


def test_validate_step_env_wired(action):
    step = step_named(action, "Validate Inputs")
    # LC_ALL is a literal, not an input: it pins the ASCII allowlist ranges.
    assert step["env"] == {**SCAN_ENV_EXPECTED, "LC_ALL": "C"}


def test_validation_precedes_all_setup_and_install_steps(action):
    names = [s.get("name") for s in action["runs"]["steps"]]
    # The SARIF cleanup (#592, #594) deliberately runs even before validation.
    assert names[:2] == ["Clear stale SARIF reports", "Validate Inputs"]
    for later in ("Setup Python", "Install pixi", "Install Security Tools"):
        assert names.index("Validate Inputs") < names.index(later), later


def test_scan_step_defaults_match_validation_defaults(action):
    """The scan step re-applies defaults; they must not drift from validation."""
    default_line = re.compile(r'^\s*([A-Z_]+)="\$\{\1:-[^}]*\}"$', re.MULTILINE)
    validate_run = step_named(action, "Validate Inputs")["run"]
    scan_run = step_named(action, "Execute Security Scans")["run"]
    validate_defaults = default_line.findall(validate_run)
    assert set(validate_defaults) == SCAN_ENV_KEYS
    for line in default_line.finditer(validate_run):
        assert line.group(0).strip() in scan_run, line.group(0)


def test_scan_step_still_orders_side_effects_after_defaults(action):
    run = step_named(action, "Execute Security Scans")["run"]
    end = run.index("# END input defaults")
    install = 'pixi install --manifest-path "$PROJECT_DIR/%s" -e "$PIXI_ENVIRONMENT"'
    for needle in (
        "mkdir",
        install % "pixi.toml",
        install % "pyproject.toml",
        '-f "$CONFIG_FILE"',
    ):
        assert needle in run
        assert end < run.index(needle), needle


def test_upload_steps_use_normalised_defaults(action):
    upload = step_named(action, "Upload Security Reports")
    assert upload["with"]["path"] == "${{ inputs.reports-dir || 'security-reports' }}"
    sarif = step_named(action, "Upload SARIF Results to GitHub Security")
    assert "inputs.sarif-upload == ''" in sarif["if"]


# --- behavioural: the bash validation block ---------------------------------


def validation_block(action: dict) -> str:
    run = step_named(action, "Validate Inputs")["run"]
    start = run.index("# BEGIN input validation")
    end = run.index("# END input validation")
    assert start < end
    return "set -e\n" + run[start:end]


def run_validation(action: dict, **overrides: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], **overrides}
    return subprocess.run(  # noqa: S603
        ["bash", "-c", validation_block(action)],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_validation_accepts_defaults(action):
    result = run_validation(action)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "reports_dir", ["security-reports", "out/security_reports.v2", "security-medium"]
)
def test_validation_accepts_allowlisted_reports_dir(action, reports_dir):
    result = run_validation(action, REPORTS_DIR=reports_dir)
    assert result.returncode == 0, result.stderr


def test_validation_empty_reports_dir_uses_default(action):
    result = run_validation(action, REPORTS_DIR="")
    assert result.returncode == 0, result.stderr


def test_validation_reports_dir_allowlist_message_is_specific(action):
    result = run_validation(action, REPORTS_DIR="a b")
    assert result.returncode != 0
    assert "outside [A-Za-z0-9._/-]" in result.stdout


def test_validation_accepts_normal_paths(action):
    result = run_validation(
        action,
        PROJECT_DIR="sub/project",
        REPORTS_DIR="out/reports",
        CONFIG_FILE="cfg/scan.yml",
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("level", ["low", "medium", "high", "critical", "standard"])
def test_validation_accepts_all_security_levels(action, level):
    result = run_validation(action, SECURITY_LEVEL=level)
    assert result.returncode == 0, result.stderr


def test_validation_accepts_empty_inputs(action):
    result = run_validation(action, SECURITY_LEVEL="", PIXI_ENVIRONMENT="", PARALLEL="")
    assert result.returncode == 0, result.stderr


def test_validation_rejects_payload_without_running_it(action, tmp_path):
    marker = tmp_path / "payload-ran"
    result = run_validation(action, SECURITY_LEVEL=f'medium"; touch {marker} #')
    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert not marker.exists()


@pytest.mark.parametrize(
    "overrides",
    [
        {"PROJECT_DIR": "--help"},
        {"REPORTS_DIR": "-x"},
        {"REPORTS_DIR": "/abs/reports"},
        {"REPORTS_DIR": "../reports"},
        {"REPORTS_DIR": "a/../b"},
        {"REPORTS_DIR": "a/.."},
        {"REPORTS_DIR": "out\nsuccess=true"},
        {"REPORTS_DIR": "out\rsuccess=true"},
        {"REPORTS_DIR": "a\\b"},
        {"REPORTS_DIR": "..\\outside"},
        {"REPORTS_DIR": "C:reports"},
        {"REPORTS_DIR": "c:/reports"},
        {"REPORTS_DIR": "C:\\reports"},
        {"REPORTS_DIR": " a"},
        {"REPORTS_DIR": "a "},
        {"REPORTS_DIR": " ../x"},
        {"REPORTS_DIR": "a*"},
        {"REPORTS_DIR": "a?"},
        {"REPORTS_DIR": "~/x"},
        {"REPORTS_DIR": "a[b]"},
        {"REPORTS_DIR": "a{b}"},
        {"REPORTS_DIR": "a:b"},
        {"PROJECT_DIR": "a\nb"},
        {"CONFIG_FILE": "a\nb"},
        {"CONFIG_FILE": "-c"},
        {"SECURITY_LEVEL": "extreme"},
        {"PIXI_ENVIRONMENT": "--foo"},
        {"PIXI_ENVIRONMENT": "env; id"},
        {"TIMEOUT": "10; id"},
        {"TIMEOUT": "-5"},
        {"PARALLEL": "yes"},
        {"ENABLE_TRIVY": 'true" ]]; id; [[ "x'},
        {"SBOM_GENERATION": "TRUE"},
    ],
)
def test_validation_rejects_malicious_values(action, overrides):
    result = run_validation(action, **overrides)
    assert result.returncode != 0
    assert "::error::" in result.stdout
