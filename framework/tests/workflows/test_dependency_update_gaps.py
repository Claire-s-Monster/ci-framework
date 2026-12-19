"""Guards for the pixi dependency-update gaps.

Covers reusable-label-sync.yml and its template, the `audit-task` input and
exit-127 handling of the Python dependency audit jobs in reusable-ci.yml and
reusable-security.yml, and the `labels` input of reusable-pixi-lock-refresh.yml.

Walk-the-tree style assertions can pass vacuously, so every lookup asserts that
the step or key it inspects was actually found before checking its content.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from framework.tests.utils.dependency_audit_harness import run_audit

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
    assert step["shell"] == "python3 {0}"


AUDIT_STEP_SOURCES = [
    pytest.param(REUSABLE_CI, id="reusable-ci"),
    pytest.param(REUSABLE_SECURITY, id="reusable-security"),
]

# An explicit (non-default) audit-task selects the legacy path of the script.
LEGACY_TASK = "custom-audit"


def run_audit_step(
    workflow: Path,
    tmp_path: Path,
    mode: str,
    audit_task: str = LEGACY_TASK,
    fake_tasks: str = LEGACY_TASK,
    env: dict[str, str] | None = None,
):
    """Run the audit step's inline python3 body with fake pixi/syft/grype."""
    _s, _i, step = find_step(load(workflow), "python-dep-audit", "Run dependency audit")
    script = tmp_path / "step.py"
    script.write_text(step["run"], encoding="utf-8")
    return run_audit(
        tmp_path,
        script,
        AUDIT_TASK=audit_task,
        FAKE_TASKS=fake_tasks,
        FAKE_MODE=mode,
        extra_env=env,
    )


def test_reusable_ci_audit_step_uses_input_and_handles_127(tmp_path):
    doc = load(REUSABLE_CI)
    steps, index, step = find_step(doc, "python-dep-audit", "Run dependency audit")
    assert step["env"]["AUDIT_TASK"] == "${{ inputs.audit-task }}"
    assert step["shell"] == "python3 {0}"
    assert not has_interpolation(step["run"])
    assert step["continue-on-error"] is True
    gate = next(s for s in steps[index + 1 :] if s.get("name") == "Fail on CVEs")
    assert "steps.audit.outcome == 'failure'" in gate["if"]
    assert "steps.audit.outputs.status != 'missing-tool'" in gate["if"]
    assert gate["if"].startswith("inputs.fail-on-cve")
    # exit 127 -> missing-tool (step passes), any other non-zero -> findings
    (tmp_path / "m").mkdir()
    (tmp_path / "f").mkdir()
    missing = run_audit_step(REUSABLE_CI, tmp_path / "m", "missing")
    assert missing.proc.returncode == 0
    assert missing.outputs["status"] == "missing-tool"
    assert "::warning" in missing.proc.stdout
    findings = run_audit_step(REUSABLE_CI, tmp_path / "f", "vuln")
    assert findings.proc.returncode == 1
    assert findings.outputs["status"] == "findings"


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
@pytest.mark.parametrize(
    ("mode", "rc", "status"),
    [
        ("crash", 1, "crashed"),
        ("marker", 1, "crashed"),
        ("vuln", 1, "findings"),
        ("missing", 0, "missing-tool"),
        ("ok", 0, "ok"),
    ],
)
def test_audit_step_behaviour(workflow, tmp_path, mode, rc, status):
    result = run_audit_step(workflow, tmp_path, mode)
    out = result.proc.stdout
    assert result.outputs["status"] == status, result.proc.stderr
    assert result.proc.returncode == rc, out
    if mode == "crash":
        assert "::error title=Dependency audit tool crashed::" in out
        assert "Traceback (most recent call last)" in out, "must still stream"
        assert "crashed" in result.summary
    elif mode == "marker":
        assert "::error title=Dependency audit tool crashed::" in out
        assert "AUDIT_TOOL_ERROR: grype rc=1" in out, "must still stream"
        assert "Traceback" not in out
        assert "crashed" in result.summary
    else:
        assert "crashed" not in out
        assert result.summary == ""


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
@pytest.mark.parametrize(
    ("env", "rc", "status"),
    [
        ({}, 0, "ok"),
        ({"FAKE_GRYPE_RC": "2"}, 2, "findings"),
        ({"FAKE_GRYPE_RC": "1"}, 1, "crashed"),
    ],
)
def test_audit_step_builtin_behaviour(workflow, tmp_path, env, rc, status):
    """The default audit-task runs the built-in syft + grype scan."""
    result = run_audit_step(
        workflow, tmp_path, "ok", audit_task="vuln-scan", fake_tasks="", env=env
    )
    assert result.outputs["status"] == status, result.proc.stdout
    assert result.proc.returncode == rc
    assert any(c.startswith("syft scan") for c in result.calls)
    assert not any(c.startswith("pixi task") for c in result.calls)


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_task_name_match_is_exact_not_substring(workflow, tmp_path):
    result = run_audit_step(
        workflow,
        tmp_path,
        "ok",
        audit_task="audit-task-x",
        fake_tasks="audit-task-x-extra",
    )
    assert result.outputs["status"] == "crashed", result.proc.stderr
    assert not any(c.startswith("pixi run") for c in result.calls)


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_explicit_missing_task_is_crashed(workflow, tmp_path):
    result = run_audit_step(
        workflow, tmp_path, "ok", audit_task="custom-audit", fake_tasks="safety-check"
    )
    assert result.outputs["status"] == "crashed", result.proc.stderr
    assert "::error" in result.proc.stdout
    assert "custom-audit" in result.proc.stdout
    assert not any(c.startswith("pixi run") for c in result.calls), "no fallback"


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
@pytest.mark.parametrize(("mode", "rc"), [("sig139", 139), ("sig137", 137)])
def test_audit_step_signal_exit_is_crashed_without_traceback(
    workflow, tmp_path, mode, rc
):
    result = run_audit_step(workflow, tmp_path, mode)
    assert "Traceback" not in result.proc.stdout
    assert result.outputs["status"] == "crashed", result.proc.stderr
    assert result.proc.returncode == rc, result.proc.stdout
    assert "::error title=Dependency audit tool crashed::" in result.proc.stdout
    assert "crashed" in result.summary


@pytest.mark.parametrize("workflow", AUDIT_STEP_SOURCES)
def test_audit_step_crash_fails_job_regardless_of_fail_on_cve(workflow, tmp_path):
    doc = load(workflow)
    steps, index, step = find_step(doc, "python-dep-audit", "Run dependency audit")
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
    # Behavioural: a crashing audit task reports crashed with a non-zero exit,
    # which is what the crash gate keys on.
    result = run_audit_step(workflow, tmp_path, "crash")
    assert result.outputs["status"] == "crashed"
    assert result.proc.returncode != 0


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
    gate = next(s for s in steps[index + 1 :] if s.get("name") == "Fail on CVEs")
    assert "steps.audit.outcome == 'failure'" in gate["if"]
    assert "steps.audit.outputs.status != 'missing-tool'" in gate["if"]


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
