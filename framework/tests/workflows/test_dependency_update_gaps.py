"""Guards for the pixi dependency-update gaps.

Covers reusable-label-sync.yml and its template, the `audit-task` input and
exit-127 handling of the Python dependency audit jobs in reusable-ci.yml and
reusable-security.yml, and the `labels` input of reusable-pixi-lock-refresh.yml.

Walk-the-tree style assertions can pass vacuously, so every lookup asserts that
the step or key it inspects was actually found before checking its content.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
TEMPLATES = REPO_ROOT / "templates" / "github"
LABEL_SYNC = WORKFLOWS / "reusable-label-sync.yml"
LABEL_SYNC_TEMPLATE = TEMPLATES / "workflows" / "label-sync-template.yml"
AUTO_MERGE_TEMPLATE = TEMPLATES / "workflows" / "dependabot-auto-merge-template.yml"
LOCK_REFRESH = WORKFLOWS / "reusable-pixi-lock-refresh.yml"
LOCK_REFRESH_TEMPLATE = TEMPLATES / "workflows" / "pixi-lock-refresh-template.yml"
REUSABLE_CI = WORKFLOWS / "reusable-ci.yml"
REUSABLE_SECURITY = WORKFLOWS / "reusable-security.yml"

STANDARD_LABELS = {
    "dependencies",
    "python",
    "github-actions",
    "docker",
    "nodejs",
    "pixi",
}
EXPR_RE = re.compile(r"\$\{\{")


def load(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), f"{path.name} did not parse as a mapping"
    return doc


def workflow_inputs(doc: dict) -> dict:
    # PyYAML parses the bare key `on` as boolean True.
    on_block = doc.get("on", doc.get(True))
    assert isinstance(on_block, dict), "no `on:` mapping found"
    inputs = on_block["workflow_call"]["inputs"]
    assert inputs, "workflow_call inputs not found"
    return inputs


def find_step(doc: dict, job: str, name: str) -> tuple[list, int, dict]:
    steps = doc["jobs"][job]["steps"]
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return steps, index, step
    raise AssertionError(f"step {name!r} not found in job {job!r}")


def has_interpolation(run_body: str) -> bool:
    """True when a `run:` body contains a `${{ }}` expression (injection)."""
    return EXPR_RE.search(run_body) is not None


# --- classifier self-tests ---------------------------------------------------


def test_interpolation_detector_self_test():
    assert has_interpolation('echo "${{ inputs.x }}"')
    assert not has_interpolation('echo "$X"')


# --- reusable-label-sync -----------------------------------------------------


def test_label_sync_permissions_are_minimal():
    doc = load(LABEL_SYNC)
    assert doc["permissions"] == {}
    assert doc["jobs"]["sync"]["permissions"] == {"issues": "write"}


def test_label_sync_is_workflow_call_only():
    on_block = load(LABEL_SYNC).get("on", load(LABEL_SYNC).get(True))
    assert set(on_block) == {"workflow_call"}


def test_label_sync_default_labels_cover_the_standard_set():
    default = workflow_inputs(load(LABEL_SYNC))["labels"]["default"]
    names = set()
    for line in default.splitlines():
        if not line.strip():
            continue
        parts = line.split("|")
        assert len(parts) == 3, f"malformed default label line: {line!r}"
        assert re.fullmatch(r"[0-9A-Fa-f]{6}", parts[1]), line
        names.add(parts[0])
    assert names == STANDARD_LABELS


def test_label_sync_passes_inputs_through_env_only():
    doc = load(LABEL_SYNC)
    step = doc["jobs"]["sync"]["steps"][0]
    assert step["env"]["LABELS"] == "${{ inputs.labels }}"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert step["env"]["GH_REPO"] == "${{ github.repository }}"
    for job in doc["jobs"].values():
        for s in job["steps"]:
            if "run" in s:
                assert not has_interpolation(s["run"]), s.get("name")


def test_label_sync_creates_labels_with_force_and_rejects_malformed_lines():
    run = load(LABEL_SYNC)["jobs"]["sync"]["steps"][0]["run"]
    assert 'gh label create "$name"' in run
    assert "--force" in run
    assert '--color "$color"' in run
    assert '--description "' in run
    assert "exit 1" in run
    assert "continue" in run, "blank lines must be skipped"


def test_label_sync_has_timeout():
    assert load(LABEL_SYNC)["jobs"]["sync"]["timeout-minutes"]


def test_label_sync_template_shape():
    doc = load(LABEL_SYNC_TEMPLATE)
    on_block = doc.get("on", doc.get(True))
    assert set(on_block) == {"workflow_dispatch", "push"}
    assert set(on_block["push"]["paths"]) == {
        ".github/dependabot.yml",
        ".github/workflows/label-sync.yml",
    }
    assert doc["permissions"] == {}
    job = doc["jobs"]["labels"]
    assert job["permissions"] == {"issues": "write"}
    assert job["uses"].startswith(
        "Claire-s-Monster/ci-framework/.github/workflows/reusable-label-sync.yml@v"
    )
    marked = [
        line
        for line in LABEL_SYNC_TEMPLATE.read_text().splitlines()
        if "reusable-label-sync.yml@" in line and "# x-release-please-version" in line
    ]
    assert marked, "the uses: ref lacks the release-please marker"


def test_label_sync_template_is_registered_with_release_please():
    config = json.loads((REPO_ROOT / ".release-please-config.json").read_text())
    paths = {entry["path"] for entry in config["extra-files"]}
    assert "templates/github/workflows/label-sync-template.yml" in paths


def test_label_sync_is_documented():
    assert "label-sync.md" in (REPO_ROOT / "docs" / "README.md").read_text()
    assert (REPO_ROOT / "docs" / "label-sync.md").is_file()


def test_dependabot_auto_merge_template_shape():
    doc = load(AUTO_MERGE_TEMPLATE)
    assert doc.get("on", doc.get(True)) == "pull_request"
    assert doc["permissions"] == {"contents": "read"}
    job = doc["jobs"]["auto-merge"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert job["uses"].startswith(
        "Claire-s-Monster/ci-framework/.github/workflows/"
        "reusable-dependabot-auto-merge.yml@v"
    )
    assert job["with"] == {
        "merge-method": "squash",
        "approve": True,
        "include-major": False,
    }
    text = AUTO_MERGE_TEMPLATE.read_text()
    assert re.search(r"^\s*#\s+APP_CLIENT_ID:", text, re.MULTILINE)
    assert re.search(r"^\s*#\s+APP_PRIVATE_KEY:", text, re.MULTILINE)
    assert "secrets" not in job
    marked = [
        line
        for line in text.splitlines()
        if "reusable-dependabot-auto-merge.yml@" in line
        and "# x-release-please-version" in line
    ]
    assert marked, "the uses: ref lacks the release-please marker"


def test_dependabot_auto_merge_template_is_registered_with_release_please():
    config = json.loads((REPO_ROOT / ".release-please-config.json").read_text())
    paths = {entry["path"] for entry in config["extra-files"]}
    assert "templates/github/workflows/dependabot-auto-merge-template.yml" in paths
    assert "templates/github/workflows/dependabot-auto-merge-app-template.yml" in paths


def test_dependabot_auto_merge_is_documented():
    assert "dependabot-auto-merge.md" in (REPO_ROOT / "docs" / "README.md").read_text()
    assert (REPO_ROOT / "docs" / "dependabot-auto-merge.md").is_file()
    assert (
        "## Migrating from a hand-copied workflow"
        in (REPO_ROOT / "docs" / "dependabot-auto-merge.md").read_text()
    )
    assert (
        "dependabot-auto-merge-template.yml"
        in (REPO_ROOT / "templates" / "README.md").read_text()
    )


# --- python-dep-audit: audit-task and exit 127 -------------------------------


def test_reusable_ci_audit_task_input_default():
    declared = workflow_inputs(load(REUSABLE_CI))["audit-task"]
    assert declared["default"] == "vuln-scan"
    assert declared["type"] == "string"


def test_reusable_security_audit_task_input_default():
    declared = workflow_inputs(load(REUSABLE_SECURITY))["audit-task"]
    assert declared["default"] == "vuln-scan"
    assert declared["type"] == "string"
    _s, _i, step = find_step(
        load(REUSABLE_SECURITY), "python-dep-audit", "Run dependency audit"
    )
    assert step["env"]["AUDIT_TASK"] == "${{ inputs.audit-task }}"
    assert 'pixi run -e "$PIXI_ENV" "$AUDIT_TASK"' in step["run"]
    assert "safety-check 2>&1" not in step["run"]


def test_reusable_ci_audit_step_uses_input_and_handles_127():
    doc = load(REUSABLE_CI)
    steps, index, step = find_step(doc, "python-dep-audit", "Run dependency audit")
    assert step["env"]["AUDIT_TASK"] == "${{ inputs.audit-task }}"
    run = step["run"]
    assert not has_interpolation(run)
    assert '"$AUDIT_TASK"' in run
    assert 'pixi run -e "$PIXI_ENV" "$AUDIT_TASK"' in run
    assert "-eq 127" in run
    assert "::warning" in run
    assert "status=missing-tool" in run
    assert "status=findings" in run
    assert step["continue-on-error"] is True
    gate = next(s for s in steps[index + 1 :] if s.get("name") == "Fail on CVEs")
    assert "steps.audit.outcome == 'failure'" in gate["if"]
    assert "steps.audit.outputs.status != 'missing-tool'" in gate["if"]
    assert gate["if"].startswith("inputs.fail-on-cve")


FAKE_PIXI = """#!/usr/bin/env bash
if [ "$1" = "task" ]; then
  echo "${FAKE_TASKS:-vuln-scan}"
  echo "audit-task-x"
  exit 0
fi
[ -n "$FAKE_LOG" ] && echo "$*" >> "$FAKE_LOG"
case "$FAKE_MODE" in
  crash) echo "Traceback (most recent call last):"; echo "  httpx.TypeError"; exit 1 ;;
  marker) echo "AUDIT_TOOL_ERROR: grype rc=1"; exit 1 ;;
  sig139) echo "audit started"; exit 139 ;;
  sig137) echo "audit started"; exit 137 ;;
  vuln) echo "VULNERABILITY: pkg 1.0 has CVE-0000-0000"; exit 1 ;;
  missing) echo "syft: command not found"; exit 127 ;;
  ok) echo "No known vulnerabilities"; exit 0 ;;
esac
exit 99
"""

AUDIT_STEP_SOURCES = [
    pytest.param(REUSABLE_CI, id="reusable-ci"),
    pytest.param(REUSABLE_SECURITY, id="reusable-security"),
]


def run_audit_step(
    workflow: Path,
    tmp_path: Path,
    mode: str,
    audit_task: str = "vuln-scan",
    fake_tasks: str = "vuln-scan",
):
    """Execute the audit step's run: body with bash and a fake pixi on PATH."""
    _s, _i, step = find_step(load(workflow), "python-dep-audit", "Run dependency audit")
    script = tmp_path / "step.sh"
    script.write_text(step["run"], encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pixi = bindir / "pixi"
    pixi.write_text(FAKE_PIXI, encoding="utf-8")
    pixi.chmod(0o755)
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    output.touch()
    summary.touch()
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "FAKE_MODE": mode,
        "PIXI_ENV": "ci",
        "AUDIT_TASK": audit_task,
        "FAKE_TASKS": fake_tasks,
        "FAKE_LOG": str(tmp_path / "pixi-calls"),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    proc = subprocess.run(  # noqa: S603
        ["bash", "-e", str(script)],  # noqa: S607
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, output.read_text(), summary.read_text()


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
@pytest.mark.parametrize(
    ("mode", "rc", "status"),
    [
        ("crash", 1, "status=crashed"),
        ("marker", 1, "status=crashed"),
        ("vuln", 1, "status=findings"),
        ("missing", 0, "status=missing-tool"),
        ("ok", 0, "status=ok"),
    ],
)
def test_audit_step_behaviour(workflow, tmp_path, mode, rc, status):
    proc, output, summary = run_audit_step(workflow, tmp_path, mode)
    assert output.strip() == status, proc.stderr
    assert proc.returncode == rc, proc.stdout
    if mode == "crash":
        assert "::error title=Dependency audit tool crashed::" in proc.stdout
        assert "Traceback (most recent call last)" in proc.stdout, "must still stream"
        assert "crashed" in summary
    elif mode == "marker":
        assert "::error title=Dependency audit tool crashed::" in proc.stdout
        assert "AUDIT_TOOL_ERROR: grype rc=1" in proc.stdout, "must still stream"
        assert "Traceback" not in proc.stdout
        assert "crashed" in summary
    else:
        assert "crashed" not in proc.stdout
        assert summary == ""


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_default_vuln_scan_missing_falls_back_to_safety_check(
    workflow, tmp_path
):
    proc, output, _summary = run_audit_step(
        workflow, tmp_path, "ok", audit_task="vuln-scan", fake_tasks="safety-check"
    )
    assert proc.returncode == 0, proc.stdout
    assert output.strip() == "status=ok", proc.stderr
    assert "::warning title=vuln-scan task missing::" in proc.stdout
    assert "safety-check" in proc.stdout
    calls = (tmp_path / "pixi-calls").read_text().splitlines()
    assert calls == ["run -e ci safety-check"]


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_vuln_scan_present_runs_without_fallback(workflow, tmp_path):
    proc, output, _summary = run_audit_step(workflow, tmp_path, "ok")
    assert output.strip() == "status=ok", proc.stderr
    assert "vuln-scan task missing" not in proc.stdout
    assert (tmp_path / "pixi-calls").read_text().splitlines() == ["run -e ci vuln-scan"]


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_task_name_match_is_exact_not_substring(workflow, tmp_path):
    proc, output, _summary = run_audit_step(
        workflow,
        tmp_path,
        "ok",
        audit_task="vuln-scan",
        fake_tasks="vuln-scan-extra, safety-check",
    )
    assert output.strip() == "status=ok", proc.stderr
    assert "::warning title=vuln-scan task missing::" in proc.stdout
    assert (tmp_path / "pixi-calls").read_text().splitlines() == [
        "run -e ci safety-check"
    ]


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_scans_the_selected_pixi_environment(workflow):
    _s, _i, step = find_step(load(workflow), "python-dep-audit", "Run dependency audit")
    assert step["env"]["VULN_SCAN_ENV"] == "${{ inputs.pixi-environment }}"


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_explicit_missing_task_has_no_fallback(workflow, tmp_path):
    proc, output, _summary = run_audit_step(
        workflow, tmp_path, "ok", audit_task="custom-audit", fake_tasks="safety-check"
    )
    assert output.strip() == "status=skipped", proc.stderr
    assert "::warning title=vuln-scan task missing" not in proc.stdout


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
@pytest.mark.parametrize(("mode", "rc"), [("sig139", 139), ("sig137", 137)])
def test_audit_step_signal_exit_is_crashed_without_traceback(
    workflow, tmp_path, mode, rc
):
    proc, output, summary = run_audit_step(workflow, tmp_path, mode)
    assert "Traceback" not in proc.stdout
    assert output.strip() == "status=crashed", proc.stderr
    assert proc.returncode == rc, proc.stdout
    assert "::error title=Dependency audit tool crashed::" in proc.stdout
    assert "crashed" in summary


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_crash_fails_job_regardless_of_fail_on_cve(workflow):
    doc = load(workflow)
    steps, index, step = find_step(doc, "python-dep-audit", "Run dependency audit")
    assert "status=crashed" in step["run"]
    assert "Traceback (most recent call last)" in step["run"]
    assert "grep -q '^AUDIT_TOOL_ERROR:' \"$LOG\"" in step["run"]
    assert step["continue-on-error"] is True
    gate = next(s for s in steps[index + 1 :] if s.get("name") == "Fail on CVEs")
    assert gate["if"] == (
        "inputs.fail-on-cve && steps.audit.outcome == 'failure'"
        " && steps.audit.outputs.status != 'missing-tool'"
        " && steps.audit.outputs.status != 'crashed'"
    )
    crash_gate = next(
        s for s in steps[index + 1 :] if s.get("name") == "Fail on audit tool crash"
    )
    assert crash_gate["if"] == "steps.audit.outputs.status == 'crashed'"
    assert "fail-on-cve" not in crash_gate["if"]
    assert not has_interpolation(crash_gate["run"])
    assert "exit 1" in crash_gate["run"]


def test_reusable_security_pixi_environment_input_default():
    declared = workflow_inputs(load(REUSABLE_SECURITY))["pixi-environment"]
    assert declared["default"] == "ci"
    assert declared["type"] == "string"


def test_reusable_security_audit_job_has_no_hardcoded_ci_env():
    doc = load(REUSABLE_SECURITY)
    steps, index, step = find_step(doc, "python-dep-audit", "Run dependency audit")
    assert step["env"]["PIXI_ENV"] == "${{ inputs.pixi-environment }}"
    for s in steps:
        run = s.get("run", "")
        assert not has_interpolation(run)
        assert not re.search(r"-e ci\b", run), s.get("name")
    run = step["run"]
    assert "-eq 127" in run
    assert "::warning" in run
    assert "status=missing-tool" in run
    gate = next(s for s in steps[index + 1 :] if s.get("name") == "Fail on CVEs")
    assert "steps.audit.outcome == 'failure'" in gate["if"]
    assert "steps.audit.outputs.status != 'missing-tool'" in gate["if"]
    install = next(s for s in steps if s.get("name") == "Install Dependencies")
    assert install["env"]["PIXI_ENV"] == "${{ inputs.pixi-environment }}"


# --- lock refresh labels -----------------------------------------------------


def test_lock_refresh_labels_input_default():
    declared = workflow_inputs(load(LOCK_REFRESH))["labels"]
    assert declared["default"] == "dependencies,pixi"
    assert declared["type"] == "string"


def test_lock_refresh_pr_step_ensures_and_applies_labels():
    doc = load(LOCK_REFRESH)
    _steps, _index, step = find_step(doc, "refresh", "Open or update pull request")
    assert step["env"]["PR_LABELS"] == "${{ inputs.labels }}"
    run = step["run"]
    assert not has_interpolation(run)
    assert 'gh label create "$label" --force' in run
    assert "::warning" in run
    assert "--label" in run
    assert "--add-label" in run
    assert run.index("gh label create") < run.index("gh pr create")
    assert run.index("gh label create") < run.index("gh pr edit")


def test_lock_refresh_template_has_active_with_block():
    doc = load(LOCK_REFRESH_TEMPLATE)
    with_block = doc["jobs"]["refresh"]["with"]
    assert with_block == {
        "target-branch": "development",
        "environments": "",
        "auto-merge": True,
        "labels": "dependencies,pixi",
    }
    inputs = workflow_inputs(load(LOCK_REFRESH))
    # The template opts in to auto-merge; the workflow's own default stays false.
    assert inputs["auto-merge"]["default"] is False
    for key, value in with_block.items():
        if key == "auto-merge":
            continue
        assert inputs[key]["default"] == value, key
    text = LOCK_REFRESH_TEMPLATE.read_text()
    assert re.search(r"^\s*#\s+APP_CLIENT_ID:", text, re.MULTILINE)
    assert re.search(r"^\s*#\s+APP_PRIVATE_KEY:", text, re.MULTILINE)
    assert "secrets" not in doc["jobs"]["refresh"]


# --- dependabot template and docs --------------------------------------------


def test_dependabot_template_warns_pixi_projects_off_pip():
    text = (TEMPLATES / "dependabot.yml").read_text()
    pip_at = text.index('package-ecosystem: "pip"')
    preamble = text[:pip_at]
    assert "PIXI PROJECTS: DELETE THIS BLOCK" in preamble
    assert "pixi-lock-refresh-template.yml" in preamble
    assert "github-actions" in preamble


def test_docs_have_dependabot_and_pixi_section():
    text = (REPO_ROOT / "docs" / "pixi-lock-refresh.md").read_text()
    assert "## Dependabot and pixi" in text
    assert "label-sync.md" in text
    assert "`labels`" in text
