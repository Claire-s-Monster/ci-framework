"""Outsider-PR guard in reusable-ci.yml.

The guard is a root job with no job-level `if:` (a skipped root would skip its
dependents on push). Its decision script is extracted from the workflow and
executed against a matrix of event payloads. Every other job must reach the
guard through `needs`, verified by walking the graph (with a self-test so the
walk cannot pass vacuously).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(".github/workflows/reusable-ci.yml")
ENFORCING = Path(".github/workflows/reusable-pr-author-guard.yml")
TEMPLATE = Path("templates/github/workflows/pr-author-guard-template.yml")
GUARD = "pr-author-guard"
MIN_JOBS = 20
BASE = "acme/app"


def _strip_comments(text: str) -> str:
    return re.sub(r"(?m)^\s*#.*$", "", text)


def _workflow(path: Path = WORKFLOW) -> dict:
    return yaml.safe_load(path.read_text())


def _guard_step(path: Path) -> dict:
    return next(s for s in _workflow(path)["jobs"][GUARD]["steps"] if "run" in s)


def _jobs() -> dict:
    return _workflow()["jobs"]


def _inputs() -> dict:
    # PyYAML parses the bare `on:` key as boolean True.
    workflow = _workflow()
    on = workflow["on"] if "on" in workflow else workflow[True]
    return on["workflow_call"]["inputs"]


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _step() -> dict:
    return _guard_step(WORKFLOW)


def _unguarded(jobs: dict, guard: str) -> list[str]:
    """Jobs (other than the guard) with a needs path that misses the guard."""

    def reaches(name: str, seen: frozenset[str]) -> bool:
        if name == guard:
            return True
        if name in seen:
            return False
        deps = _needs(jobs[name])
        return bool(deps) and all(reaches(d, seen | {name}) for d in deps)

    return sorted(n for n in jobs if n != guard and not reaches(n, frozenset()))


def test_inputs_and_defaults():
    inputs = _inputs()
    assert inputs["enable-outsider-pr-guard"]["type"] == "boolean"
    assert inputs["enable-outsider-pr-guard"]["default"] is True
    assert inputs["trusted-author-associations"]["type"] == "string"
    assert inputs["trusted-author-associations"]["default"] == (
        "OWNER,MEMBER,COLLABORATOR"
    )
    assert inputs["trusted-pr-authors"]["type"] == "string"
    assert inputs["trusted-pr-authors"]["default"] == ""
    for name in (
        "enable-outsider-pr-guard",
        "trusted-author-associations",
        "trusted-pr-authors",
    ):
        assert inputs[name]["required"] is False
        assert inputs[name]["description"]


def test_guard_has_no_job_level_if():
    job = _jobs()[GUARD]
    assert "if" not in job
    assert "needs" not in job


def test_guard_is_least_privilege_without_checkout():
    job = _jobs()[GUARD]
    assert job["permissions"] == {"contents": "read"}
    assert not any("uses" in s for s in job["steps"])


def _env_bindings() -> dict[str, str]:
    return {
        "ENABLED": "${{ inputs.enable-outsider-pr-guard }}",
        "EVENT": "${{ github.event_name }}",
        "BASE_REPO": "${{ github.repository }}",
        "HEAD_REPO": "${{ github.event.pull_request.head.repo.full_name }}",
        "ASSOC": "${{ github.event.pull_request.author_association }}",
        "AUTHOR": "${{ github.event.pull_request.user.login }}",
        "TRUSTED_ASSOC": "${{ inputs.trusted-author-associations }}",
        "TRUSTED_AUTHORS": "${{ inputs.trusted-pr-authors }}",
    }


@pytest.mark.parametrize("path", [WORKFLOW, ENFORCING])
def test_guard_step_uses_env_not_interpolation(path):
    step = _guard_step(path)
    assert "${{" not in step["run"]
    assert step["env"] == _env_bindings()


def test_env_binding_map_is_not_vacuous():
    bindings = _env_bindings()
    assert len(bindings) == 8
    assert all(v.startswith("${{ ") and v.endswith(" }}") for v in bindings.values())


_STATUS_FUNCS = ("always()", "failure()", "cancelled()")


def _runs_after_failure(job: dict) -> bool:
    return any(f in str(job.get("if", "")) for f in _STATUS_FUNCS)


def test_every_other_job_transitively_needs_guard():
    jobs = _jobs()
    assert len(jobs) >= MIN_JOBS
    assert _unguarded(jobs, GUARD) == []


def test_no_job_but_summary_can_run_after_guard_failure():
    jobs = _jobs()
    offenders = sorted(
        n for n, j in jobs.items() if n != "summary" and _runs_after_failure(j)
    )
    assert offenders == []
    assert _runs_after_failure(jobs["summary"])


def test_status_function_detector_self_test():
    assert _runs_after_failure({"if": "${{ always() && x }}"})
    assert _runs_after_failure({"if": "failure()"})
    assert _runs_after_failure({"if": "cancelled()"})
    assert not _runs_after_failure({"if": "github.event_name == 'push'"})
    assert not _runs_after_failure({})


def test_scripts_are_byte_identical():
    ci = _guard_step(WORKFLOW)
    enforcing = _guard_step(ENFORCING)
    assert ci["run"].strip()
    assert ci["run"] == enforcing["run"]
    assert ci["env"] == enforcing["env"]


def test_enforcing_inputs_match_reusable_ci():
    ci_inputs = _inputs()
    enforcing = _workflow(ENFORCING)
    on = enforcing["on"] if "on" in enforcing else enforcing[True]
    for name in (
        "enable-outsider-pr-guard",
        "trusted-author-associations",
        "trusted-pr-authors",
    ):
        assert on["workflow_call"]["inputs"][name] == ci_inputs[name]
    assert set(on) == {"workflow_call"}
    assert "secrets" not in on["workflow_call"]


def test_enforcing_workflow_hard_constraints():
    text = _strip_comments(ENFORCING.read_text())
    wf = _workflow(ENFORCING)
    assert wf["permissions"] == {}
    assert list(wf["jobs"]) == [GUARD]
    job = wf["jobs"][GUARD]
    assert job["name"] == "PR Author Guard"
    assert job["permissions"] == {}
    assert "if" not in job
    assert "needs" not in job
    assert job["steps"]
    for step in job["steps"]:
        assert "uses" not in step, "no checkout or other action allowed"
        assert "${{" not in step.get("run", ""), "event values only via env"
    assert "checkout" not in text
    assert "secrets" not in text
    assert "inherit" not in text
    assert "github.head_ref" not in text


def test_caller_template_constraints():
    wf = _workflow(TEMPLATE)
    on = wf["on"] if "on" in wf else wf[True]
    assert set(on) == {"pull_request_target"}
    assert on["pull_request_target"]["types"] == [
        "opened",
        "reopened",
        "synchronize",
        "edited",
        "ready_for_review",
    ]
    assert on["pull_request_target"]["branches"] == ["main", "development"]
    assert wf["permissions"] == {}
    assert list(wf["jobs"]) == [GUARD]
    job = wf["jobs"][GUARD]
    assert job["permissions"] == {}
    assert job["uses"].startswith(
        "Claire-s-Monster/ci-framework/.github/workflows/reusable-pr-author-guard.yml@"
    )
    assert "steps" not in job
    assert "secrets" not in job
    assert "secrets" not in _strip_comments(TEMPLATE.read_text())


def test_branch_filters_are_consistent_across_ci_templates():
    paths = [
        *Path("templates/github/workflows").glob("*ci-template.yml"),
        Path(".github/workflows/python-ci-template.yml.template"),
        *Path("examples").glob("*change-detection*.yml"),
    ]
    assert len(paths) >= 5
    for path in paths:
        text = path.read_text()
        assert not re.search(r"\bdevelop\b", text), path
        wf = yaml.safe_load(text)
        on = wf["on"] if "on" in wf else wf[True]
        assert on["push"]["branches"] == ["main", "development"], path
        assert on["pull_request"]["branches"] == ["main", "development"], path


def test_graph_walk_self_test_detects_gaps():
    fake = {
        "g": {},
        "a": {"needs": "g"},
        "b": {"needs": ["a"]},
        "c": {"needs": ["a", "loose"]},
        "loose": {},
        "cyc1": {"needs": "cyc2"},
        "cyc2": {"needs": "cyc1"},
    }
    assert _unguarded(fake, "g") == ["c", "cyc1", "cyc2", "loose"]


def test_summary_includes_guard():
    summary = _jobs()["summary"]
    assert GUARD in _needs(summary)
    env = next(s for s in summary["steps"] if s["name"] == "Generate Run Summary")[
        "env"
    ]
    assert env["PR_AUTHOR_GUARD_RESULT"] == "${{ needs.pr-author-guard.result }}"
    assert (
        'check "PR Author Guard" "$PR_AUTHOR_GUARD_RESULT" "true"'
        in (summary["steps"][0]["run"])
    )


@pytest.fixture(params=[WORKFLOW, ENFORCING], ids=["reusable-ci", "enforcing"])
def script_path(request) -> Path:
    return request.param


def _run(
    tmp_path: Path, script_path: Path = WORKFLOW, **overrides: str
) -> subprocess.CompletedProcess[str]:
    env = {
        "ENABLED": "true",
        "EVENT": "pull_request",
        "BASE_REPO": BASE,
        "HEAD_REPO": "stranger/app",
        "ASSOC": "NONE",
        "AUTHOR": "stranger",
        "TRUSTED_ASSOC": "OWNER,MEMBER,COLLABORATOR",
        "TRUSTED_AUTHORS": "",
    }
    env.update(overrides)
    env["GITHUB_STEP_SUMMARY"] = str(tmp_path / "summary.md")
    env["PATH"] = os.environ["PATH"]
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-c", _guard_step(script_path)["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


CASES = [
    ("push", {"EVENT": "push", "HEAD_REPO": ""}, 0),
    ("pull_request_target fork NONE", {"EVENT": "pull_request_target"}, 1),
    (
        "pull_request_target fork MEMBER",
        {"EVENT": "pull_request_target", "ASSOC": "MEMBER"},
        0,
    ),
    (
        "pull_request_target same repo",
        {"EVENT": "pull_request_target", "HEAD_REPO": BASE},
        0,
    ),
    (
        "assoc list newline separated",
        {"TRUSTED_ASSOC": "OWNER\nMEMBER", "ASSOC": "MEMBER"},
        0,
    ),
    (
        "assoc list newline separated first item",
        {"TRUSTED_ASSOC": "OWNER\nMEMBER\n", "ASSOC": "OWNER"},
        0,
    ),
    (
        "assoc list newline separated rejects others",
        {"TRUSTED_ASSOC": "OWNER\nMEMBER", "ASSOC": "NONE"},
        1,
    ),
    (
        "assoc list CRLF",
        {"TRUSTED_ASSOC": "OWNER\r\nMEMBER\r\n", "ASSOC": "MEMBER"},
        0,
    ),
    (
        "assoc list mixed separators",
        {"TRUSTED_ASSOC": "OWNER, COLLABORATOR\nMEMBER", "ASSOC": "COLLABORATOR"},
        0,
    ),
    ("authors CRLF", {"TRUSTED_AUTHORS": "other\r\nstranger\r\n"}, 0),
    ("authors CRLF, comma", {"TRUSTED_AUTHORS": "other,stranger\r\n"}, 0),
    ("authors only separators", {"TRUSTED_AUTHORS": " , \r\n , "}, 1),
    ("schedule", {"EVENT": "schedule", "HEAD_REPO": "", "AUTHOR": ""}, 0),
    ("dispatch", {"EVENT": "workflow_dispatch", "HEAD_REPO": ""}, 0),
    ("merge_group", {"EVENT": "merge_group", "HEAD_REPO": ""}, 0),
    ("same repo", {"HEAD_REPO": BASE, "AUTHOR": "dependabot[bot]"}, 0),
    ("same repo other case", {"HEAD_REPO": "Acme/App"}, 0),
    ("fork OWNER", {"ASSOC": "OWNER"}, 0),
    ("fork MEMBER", {"ASSOC": "MEMBER"}, 0),
    ("fork COLLABORATOR", {"ASSOC": "COLLABORATOR"}, 0),
    ("fork CONTRIBUTOR", {"ASSOC": "CONTRIBUTOR"}, 1),
    ("fork FIRST_TIME_CONTRIBUTOR", {"ASSOC": "FIRST_TIME_CONTRIBUTOR"}, 1),
    ("fork NONE", {"ASSOC": "NONE"}, 1),
    ("fork empty assoc", {"ASSOC": ""}, 1),
    (
        "allowlisted author",
        {"TRUSTED_AUTHORS": "stranger"},
        0,
    ),
    (
        "allowlist case and whitespace",
        {"AUTHOR": "Stranger", "TRUSTED_AUTHORS": "  other ,  STRANGER  "},
        0,
    ),
    (
        "allowlist newline separated",
        {"TRUSTED_AUTHORS": "other\n  stranger\n"},
        0,
    ),
    (
        "allowlist bot login",
        {"AUTHOR": "renovate[bot]", "TRUSTED_AUTHORS": "renovate[bot]"},
        0,
    ),
    ("author not in allowlist", {"TRUSTED_AUTHORS": "someone,else"}, 1),
    ("allowlist substring is not a match", {"TRUSTED_AUTHORS": "strange"}, 1),
    ("null head repo", {"HEAD_REPO": ""}, 1),
    ("null head repo, trusted assoc", {"HEAD_REPO": "", "ASSOC": "MEMBER"}, 0),
    (
        "custom trusted assoc",
        {"TRUSTED_ASSOC": "CONTRIBUTOR", "ASSOC": "CONTRIBUTOR"},
        0,
    ),
    (
        "assoc list case and whitespace",
        {"TRUSTED_ASSOC": " member , owner", "ASSOC": "MEMBER"},
        0,
    ),
    (
        "empty trusted assoc falls back to default",
        {"TRUSTED_ASSOC": "", "ASSOC": "OWNER"},
        0,
    ),
    (
        "empty trusted assoc still blocks outsiders",
        {"TRUSTED_ASSOC": "", "ASSOC": "NONE"},
        1,
    ),
    ("disabled blocks nothing", {"ENABLED": "false"}, 0),
]


@pytest.mark.parametrize(
    ("overrides", "code"),
    [(o, c) for _, o, c in CASES],
    ids=[n for n, _, _ in CASES],
)
def test_guard_decision_matrix(tmp_path, script_path, overrides, code):
    proc = _run(tmp_path, script_path, **overrides)
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert (tmp_path / "summary.md").read_text().strip()


def test_block_message_names_author_association_and_remedy(tmp_path, script_path):
    proc = _run(tmp_path, script_path, AUTHOR="mallory", ASSOC="NONE")
    assert proc.returncode == 1
    assert "::error" in proc.stdout
    assert "mallory" in proc.stdout
    assert "NONE" in proc.stdout
    assert "trusted-pr-authors" in proc.stdout
    assert "enable-outsider-pr-guard" in proc.stdout
    assert "BLOCKED" in (tmp_path / "summary.md").read_text()


def test_matrix_covers_both_outcomes():
    codes = {c for _, _, c in CASES}
    assert codes == {0, 1}
