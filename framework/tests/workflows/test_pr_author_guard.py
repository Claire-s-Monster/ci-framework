"""Outsider-PR guard in reusable-ci.yml.

The guard is a root job with no job-level `if:` (a skipped root would skip its
dependents on push). Its decision script is extracted from the workflow and
executed against a matrix of event payloads. Every other job must reach the
guard through `needs`, verified by walking the graph (with a self-test so the
walk cannot pass vacuously).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(".github/workflows/reusable-ci.yml")
GUARD = "pr-author-guard"
MIN_JOBS = 20
BASE = "acme/app"


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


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
    return next(s for s in _jobs()[GUARD]["steps"] if "run" in s)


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


def test_guard_step_uses_env_not_interpolation():
    step = _step()
    assert "${{" not in step["run"]
    assert {
        "ENABLED",
        "EVENT",
        "BASE_REPO",
        "HEAD_REPO",
        "ASSOC",
        "AUTHOR",
        "TRUSTED_ASSOC",
        "TRUSTED_AUTHORS",
    } <= set(step["env"])


def test_every_other_job_transitively_needs_guard():
    jobs = _jobs()
    assert len(jobs) >= MIN_JOBS
    assert _unguarded(jobs, GUARD) == []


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


def _run(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess[str]:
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
        ["bash", "--noprofile", "--norc", "-e", "-c", _step()["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


CASES = [
    ("push", {"EVENT": "push", "HEAD_REPO": ""}, 0),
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
def test_guard_decision_matrix(tmp_path, overrides, code):
    proc = _run(tmp_path, **overrides)
    assert proc.returncode == code, proc.stdout + proc.stderr
    assert (tmp_path / "summary.md").read_text().strip()


def test_block_message_names_author_association_and_remedy(tmp_path):
    proc = _run(tmp_path, AUTHOR="mallory", ASSOC="NONE")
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
