"""Outsider-PR guard in reusable-ci.yml.

The guard is a root job with no job-level `if:` (a skipped root would skip its
dependents on push). Its decision script is extracted from the workflow and
executed against a matrix of event payloads. Every other job must reach the
guard through `needs`, verified by walking the graph (with a self-test so the
walk cannot pass vacuously).
"""

from __future__ import annotations

import json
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


@pytest.mark.parametrize("path", [WORKFLOW, ENFORCING])
def test_decision_step_cannot_be_disabled(path):
    # An `if:` (even `if: false`) or continue-on-error would neuter the guard.
    step = _guard_step(path)
    assert "if" not in step
    assert "continue-on-error" not in step
    job = _workflow(path)["jobs"][GUARD]
    assert "if" not in job
    assert "continue-on-error" not in job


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


JOB_PERMISSIONS = {"pull-requests": "write"}
DECIDE = "Check PR author"
FLAG = "Flag blocked PR"
CLEAR = "Clear outsider flag"
# The only step conditions allowed; the decision step must have none.
EXPECTED_IF = {
    DECIDE: None,
    FLAG: "failure() && steps.decide.outcome == 'failure'",
    CLEAR: "success()",
}
MARKER = "<!-- pr-author-guard -->"


def _norm_if(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    match = re.fullmatch(r"\$\{\{(.*)\}\}", text, re.DOTALL)
    return (match.group(1) if match else text).strip()


def test_if_normalizer_self_test():
    assert _norm_if(None) is None
    assert _norm_if("${{ always() }}") == "always()"
    assert _norm_if("  success()  ") == "success()"
    assert _norm_if(False) == "False"
    assert _norm_if("false") == "false"


def _step_by_name(name: str) -> dict:
    steps = _workflow(ENFORCING)["jobs"][GUARD]["steps"]
    return next(s for s in steps if s["name"] == name)


def test_enforcing_workflow_hard_constraints():
    text = _strip_comments(ENFORCING.read_text())
    wf = _workflow(ENFORCING)
    assert wf["permissions"] == {}
    assert list(wf["jobs"]) == [GUARD]
    job = wf["jobs"][GUARD]
    assert job["name"] == "PR Author Guard"
    assert job["permissions"] == JOB_PERMISSIONS
    assert "if" not in job
    assert "continue-on-error" not in job
    assert "needs" not in job
    assert [s["name"] for s in job["steps"]] == [DECIDE, FLAG, CLEAR]
    for step in job["steps"]:
        assert "uses" not in step, "no checkout or other action allowed"
        assert "${{" not in step.get("run", ""), "event values only via env"
        assert "continue-on-error" not in step
        assert _norm_if(step.get("if")) == EXPECTED_IF[step["name"]]
    assert "checkout" not in text
    assert "secrets" not in text
    assert "inherit" not in text
    assert "github.head_ref" not in text


def test_decision_step_is_the_only_failing_step():
    # The job must fail on a block because the decision step fails, not because
    # a later step does; the flag step only runs after that failure.
    assert _step_by_name(DECIDE)["id"] == "decide"
    assert _step_by_name(FLAG)["if"] == EXPECTED_IF[FLAG]
    assert "exit 1" in _step_by_name(DECIDE)["run"]
    for name in (FLAG, CLEAR):
        assert "exit 1" not in _step_by_name(name)["run"]


def test_flag_and_clear_steps_run_only_on_their_outcome():
    assert "failure()" in _step_by_name(FLAG)["if"]
    assert "steps.decide.outcome == 'failure'" in _step_by_name(FLAG)["if"]
    assert _step_by_name(CLEAR)["if"] == "success()"


@pytest.mark.parametrize("name", [FLAG, CLEAR])
def test_flag_steps_bind_event_values_through_env(name):
    step = _step_by_name(name)
    env = step["env"]
    assert env["GH_TOKEN"] == "${{ github.token }}"
    assert env["PR_NUMBER"] == "${{ github.event.pull_request.number }}"
    assert env["REPO"] == "${{ github.repository }}"
    assert not any(v.startswith("${{ secrets") for v in env.values()), (
        "no secrets in env"
    )
    if name == FLAG:
        assert env["AUTHOR"] == "${{ github.event.pull_request.user.login }}"


def test_caller_template_constraints():
    wf = _workflow(TEMPLATE)
    on = wf["on"] if "on" in wf else wf[True]
    assert set(on) == {"pull_request_target", "merge_group"}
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
    assert job["permissions"] == JOB_PERMISSIONS
    assert "if" not in job
    assert "continue-on-error" not in job
    assert "needs" not in job
    assert "steps" not in job
    assert "secrets" not in job
    assert "secrets" not in _strip_comments(TEMPLATE.read_text())


def test_caller_template_triggers_on_merge_group():
    wf = _workflow(TEMPLATE)
    on = wf["on"] if "on" in wf else wf[True]
    assert "merge_group" in on


def test_guard_workflows_have_no_concurrency():
    # A guessable group lets a PR-controlled workflow cancel the guard.
    for path in (TEMPLATE, ENFORCING):
        wf = _workflow(path)
        assert "concurrency" not in wf, path
        for job in wf["jobs"].values():
            assert "concurrency" not in job, path
    assert "pr-author-guard-${{" not in TEMPLATE.read_text()


def test_docs_cover_bot_opened_prs():
    text = Path("docs/ci-workflow-guide.md").read_text()
    assert "#### Bot-opened PRs (release-please)" in text
    assert "CI_BOT_TOKEN" in text
    assert "GITHUB_TOKEN" in text
    assert "GitHub App token" in text
    assert "CI_BOT_TOKEN" in TEMPLATE.read_text()


def test_merge_group_passes_and_steps_skip_without_pr_number(tmp_path, script_path):
    proc = _run(tmp_path, script_path, EVENT="merge_group", HEAD_REPO="", ASSOC="")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for name in (FLAG, CLEAR):
        sub = tmp_path / name.replace(" ", "_")
        sub.mkdir()
        proc, calls = _run_gh_step(sub, name, PR_NUMBER="")
        assert proc.returncode == 0
        assert calls == []


def test_ordinary_ci_templates_do_not_trigger_on_edited():
    # Documented gap: a per-job `edited` filter would let a skipped required
    # check replace a red one, and `edited` would cancel in-progress runs.
    text = Path("docs/ci-workflow-guide.md").read_text()
    assert "Known gap" in text
    assert "Merge queue" in text


def test_caller_template_pins_a_full_sha_with_version_comment():
    line = next(
        ln for ln in TEMPLATE.read_text().splitlines() if ln.strip().startswith("uses:")
    )
    assert re.fullmatch(
        r"\s*uses: Claire-s-Monster/ci-framework/\.github/workflows/"
        r"reusable-pr-author-guard\.yml@[0-9a-f]{40}"
        r"  # v\d+\.\d+\.\d+",
        line,
    ), line
    assert "@v5.7.0" not in TEMPLATE.read_text()
    # A marked SHA line would break the release-please marker walk.
    assert "x-release-please-version" not in _strip_comments(TEMPLATE.read_text())
    assert "x-release-please-version" not in line


def test_caller_template_states_default_branch_requirement():
    text = TEMPLATE.read_text()
    assert "DEFAULT BRANCH" in text
    assert "ci / ✅ CI Summary" in text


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
        # Default types: `edited` would re-run and cancel CI on every title edit.
        assert "types" not in on["pull_request"], path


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


# --- flag / clear steps against a stubbed `gh` on PATH -----------------------

GH_STUB = """#!/usr/bin/env bash
args="$*"
printf '%s\\n' "${args//$'\\n'/ }" >> "$GH_LOG"
for a in "$@"; do
  if [[ "$a" == body=* ]]; then printf '%s' "${a#body=}" > "$GH_LOG.body"; fi
done
if [[ -n "${GH_FAIL:-}" && "$args" == *"${GH_FAIL_ON:-}"* ]]; then echo "${GH_FAIL}" >&2; exit 1; fi
jq_expr=""
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "--jq" ]]; then jq_expr="$2"; fi
  shift
done
case "$args" in
  *"--method POST"*) ;;
  *"--method DELETE"*) ;;
  *"--method PATCH"*) ;;
  *)
    if [[ -n "${GH_COMMENTS_JSON:-}" ]]; then
      printf '%s' "$GH_COMMENTS_JSON" | jq -r "$jq_expr"
    else
      printf '%s' "${GH_COMMENT_IDS:-}"
    fi ;;
esac
"""


def _run_gh_step(
    tmp_path: Path, step_name: str, **overrides: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB)
    gh.chmod(0o755)
    log = tmp_path / "gh.log"
    log.touch()
    env = {
        "GH_TOKEN": "stub-value",  # pragma: allowlist secret
        "PR_NUMBER": "7",
        "REPO": BASE,
        "AUTHOR": "stranger",
        "GH_LOG": str(log),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    }
    env.update(overrides)
    proc = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-c", _step_by_name(step_name)["run"]],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, log.read_text().splitlines()


def test_block_without_existing_comment_labels_and_comments(tmp_path):
    proc, calls = _run_gh_step(tmp_path, FLAG)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    labels = [c for c in calls if "issues/7/labels" in c]
    assert len(labels) == 1
    assert "--method POST" in labels[0]
    assert "labels[]=outsider-pr" in labels[0]
    comments = [c for c in calls if "issues/7/comments" in c and "--method POST" in c]
    assert len(comments) == 1
    body = (tmp_path / "gh.log.body").read_text()
    assert body.startswith(MARKER)
    assert "stranger" in body
    assert "trusted-pr-authors" in body
    assert "PR Author Guard" in body
    assert "::warning" not in proc.stdout


def test_block_with_existing_comment_does_not_post_again(tmp_path):
    proc, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENT_IDS="123 active\n")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any("issues/7/labels" in c for c in calls)
    assert any("issues/7/comments" in c for c in calls), "lookup must happen"
    assert not any("issues/7/comments" in c and "--method POST" in c for c in calls)
    assert not (tmp_path / "gh.log.body").exists()


def test_dedupe_lookup_searches_for_the_marker():
    run = _step_by_name(FLAG)["run"]
    assert f'contains("{MARKER}")' in run
    assert "--paginate" in run
    assert '.user.login == "github-actions[bot]"' in run
    assert '.user.type == "Bot"' in run


def _comment(cid: int, login: str, body: str, kind: str = "Bot") -> dict:
    return {"id": cid, "user": {"login": login, "type": kind}, "body": body}


BOT = "github-actions[bot]"


def test_marker_comment_by_another_user_does_not_suppress_ours(tmp_path):
    spoof = json.dumps([_comment(5, "mallory", f"{MARKER}\nall fine", "User")])
    proc, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=spoof)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    posts = [c for c in calls if "issues/7/comments" in c and "--method POST" in c]
    assert len(posts) == 1
    assert (tmp_path / "gh.log.body").read_text().startswith(MARKER)


def test_marker_comment_by_bot_login_with_user_type_is_not_enough(tmp_path):
    spoof = json.dumps([_comment(5, BOT, f"{MARKER}\nx", "User")])
    _, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=spoof)
    assert any("issues/7/comments" in c and "--method POST" in c for c in calls)


def test_marker_comment_by_github_actions_bot_is_deduped(tmp_path):
    ours = json.dumps(
        [_comment(5, "mallory", "hello", "User"), _comment(6, BOT, f"{MARKER}\nwarn")]
    )
    proc, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=ours)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any("issues/7/comments" in c and "--method POST" in c for c in calls)
    assert not (tmp_path / "gh.log.body").exists()


def test_pass_removes_label(tmp_path):
    proc, calls = _run_gh_step(tmp_path, CLEAR)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    deletes = [c for c in calls if "--method DELETE" in c]
    assert len(deletes) == 1
    assert "repos/acme/app/issues/7/labels/outsider-pr" in deletes[0]
    assert not any("--method PATCH" in c for c in calls)
    assert "::warning" not in proc.stdout


def test_pass_updates_our_stale_comment_to_cleared(tmp_path):
    comments = json.dumps(
        [
            _comment(5, "mallory", f"{MARKER}\nspoof", "User"),
            _comment(
                6, BOT, f"{MARKER}\n**PR Author Guard: untrusted outside author.**"
            ),
        ]
    )
    proc, calls = _run_gh_step(
        tmp_path,
        CLEAR,
        GH_COMMENTS_JSON=comments,
        REASON="fork PR by stranger allowed (listed in trusted-pr-authors)",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any("--method DELETE" in c for c in calls), "label still removed"
    patches = [c for c in calls if "--method PATCH" in c]
    assert len(patches) == 1
    assert "issues/comments/6" in patches[0]
    body = (tmp_path / "gh.log.body").read_text()
    assert body.startswith(MARKER)
    assert "cleared" in body
    assert "listed in trusted-pr-authors" in body
    assert "::warning" not in proc.stdout


def test_pass_does_not_rewrite_an_already_cleared_comment(tmp_path):
    comments = json.dumps(
        [_comment(6, BOT, f"{MARKER}\n**PR Author Guard: cleared.**")]
    )
    proc, calls = _run_gh_step(tmp_path, CLEAR, GH_COMMENTS_JSON=comments)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not any("--method PATCH" in c for c in calls)


def test_clear_step_gets_reason_from_decision_output():
    env = _step_by_name(CLEAR)["env"]
    assert env["REASON"] == "${{ steps.decide.outputs.reason }}"


def test_block_after_clear_reopens_the_cleared_comment(tmp_path):
    cleared = json.dumps(
        [_comment(6, BOT, f"{MARKER}\n**PR Author Guard: cleared.**\n\nx")]
    )
    proc, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=cleared)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert any("issues/7/labels" in c and "--method POST" in c for c in calls)
    assert not any("issues/7/comments" in c and "--method POST" in c for c in calls)
    patches = [c for c in calls if "--method PATCH" in c]
    assert len(patches) == 1
    assert "issues/comments/6" in patches[0]
    body = (tmp_path / "gh.log.body").read_text()
    assert body.startswith(MARKER)
    assert "untrusted outside author" in body
    assert "cleared" not in body


def test_block_clear_block_roundtrip(tmp_path):
    warn_dir, clear_dir, again_dir = (tmp_path / d for d in ("a", "b", "c"))
    for d in (warn_dir, clear_dir, again_dir):
        d.mkdir()
    _, calls = _run_gh_step(warn_dir, FLAG)
    assert any("issues/7/comments" in c and "--method POST" in c for c in calls)
    warning = (warn_dir / "gh.log.body").read_text()

    listing = json.dumps([_comment(6, BOT, warning)])
    _, calls = _run_gh_step(clear_dir, CLEAR, GH_COMMENTS_JSON=listing)
    assert any("issues/comments/6" in c and "--method PATCH" in c for c in calls)
    cleared = (clear_dir / "gh.log.body").read_text()
    assert "PR Author Guard: cleared" in cleared

    listing = json.dumps([_comment(6, BOT, cleared)])
    _, calls = _run_gh_step(again_dir, FLAG, GH_COMMENTS_JSON=listing)
    assert any("issues/comments/6" in c and "--method PATCH" in c for c in calls)
    assert (again_dir / "gh.log.body").read_text() == warning

    # Blocked twice in a row: the active warning is left alone.
    listing = json.dumps([_comment(6, BOT, warning)])
    again2 = tmp_path / "d"
    again2.mkdir()
    _, calls = _run_gh_step(again2, FLAG, GH_COMMENTS_JSON=listing)
    assert not any("--method PATCH" in c for c in calls)
    assert not any("issues/7/comments" in c and "--method POST" in c for c in calls)


def test_cleared_comment_says_label_removed_only_on_success(tmp_path):
    comments = json.dumps([_comment(6, BOT, f"{MARKER}\nwarn")])
    _run_gh_step(tmp_path, CLEAR, GH_COMMENTS_JSON=comments)
    assert "label has been removed" in (tmp_path / "gh.log.body").read_text()


def test_cleared_comment_does_not_claim_removal_when_delete_fails(tmp_path):
    comments = json.dumps([_comment(6, BOT, f"{MARKER}\nwarn")])
    proc, _ = _run_gh_step(
        tmp_path,
        CLEAR,
        GH_COMMENTS_JSON=comments,
        GH_FAIL="gh: Forbidden (HTTP 403)",
        GH_FAIL_ON="--method DELETE",
    )
    assert "::warning" in proc.stdout
    body = (tmp_path / "gh.log.body").read_text()
    assert "could not be removed" in body
    assert "has been removed" not in body


def test_cleared_comment_says_removed_when_label_was_absent(tmp_path):
    comments = json.dumps([_comment(6, BOT, f"{MARKER}\nwarn")])
    _run_gh_step(
        tmp_path,
        CLEAR,
        GH_COMMENTS_JSON=comments,
        GH_FAIL="gh: Not Found (HTTP 404)",
        GH_FAIL_ON="--method DELETE",
    )
    assert "has been removed" in (tmp_path / "gh.log.body").read_text()


def test_duplicate_bot_warnings_keep_only_the_oldest(tmp_path):
    dupes = json.dumps(
        [
            _comment(9, BOT, f"{MARKER}\nwarn"),
            _comment(6, BOT, f"{MARKER}\nwarn"),
        ]
    )
    proc, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=dupes)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    deletes = [c for c in calls if "--method DELETE" in c]
    assert len(deletes) == 1
    assert "issues/comments/9" in deletes[0]
    assert not any("--method PATCH" in c for c in calls)
    assert "::warning" not in proc.stdout


def test_duplicate_dedupe_reopens_a_cleared_oldest(tmp_path):
    dupes = json.dumps(
        [
            _comment(6, BOT, f"{MARKER}\n**PR Author Guard: cleared.**\n\nx"),
            _comment(9, BOT, f"{MARKER}\nwarn"),
        ]
    )
    _, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=dupes)
    assert any("--method DELETE" in c and "issues/comments/9" in c for c in calls)
    patches = [c for c in calls if "--method PATCH" in c]
    assert len(patches) == 1
    assert "issues/comments/6" in patches[0]
    assert "untrusted outside author" in (tmp_path / "gh.log.body").read_text()


def test_dedupe_ignores_marker_comments_by_non_bots(tmp_path):
    mixed = json.dumps(
        [
            _comment(3, "mallory", f"{MARKER}\nx", "User"),
            _comment(9, BOT, f"{MARKER}\nwarn"),
        ]
    )
    _, calls = _run_gh_step(tmp_path, FLAG, GH_COMMENTS_JSON=mixed)
    assert not any("--method DELETE" in c for c in calls)


STUCK = (
    f"{MARKER}\n**PR Author Guard: cleared.**\n\nx. "
    "The `outsider-pr` label could not be removed; a maintainer should remove it."
)


def test_pass_rewrites_stuck_cleared_comment_after_removal_succeeds(tmp_path):
    comments = json.dumps([_comment(6, BOT, STUCK)])
    proc, calls = _run_gh_step(tmp_path, CLEAR, GH_COMMENTS_JSON=comments)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len([c for c in calls if "--method PATCH" in c]) == 1
    body = (tmp_path / "gh.log.body").read_text()
    assert "has been removed" in body
    assert "could not be removed" not in body


def test_pass_rewrites_stuck_comment_when_label_already_absent(tmp_path):
    comments = json.dumps([_comment(6, BOT, STUCK)])
    _, calls = _run_gh_step(
        tmp_path,
        CLEAR,
        GH_COMMENTS_JSON=comments,
        GH_FAIL="gh: Not Found (HTTP 404)",
        GH_FAIL_ON="--method DELETE",
    )
    assert any("--method PATCH" in c for c in calls)


def test_pass_leaves_stuck_comment_when_removal_still_fails(tmp_path):
    comments = json.dumps([_comment(6, BOT, STUCK)])
    _, calls = _run_gh_step(
        tmp_path,
        CLEAR,
        GH_COMMENTS_JSON=comments,
        GH_FAIL="gh: Forbidden (HTTP 403)",
        GH_FAIL_ON="--method DELETE",
    )
    assert not any("--method PATCH" in c for c in calls)


def test_pass_ignores_missing_label(tmp_path):
    proc, _ = _run_gh_step(
        tmp_path,
        CLEAR,
        GH_FAIL="gh: Not Found (HTTP 404)",
        GH_FAIL_ON="--method DELETE",
    )
    assert proc.returncode == 0
    assert "::warning" not in proc.stdout


def test_pass_warns_on_other_label_removal_failure(tmp_path):
    proc, _ = _run_gh_step(
        tmp_path,
        CLEAR,
        GH_FAIL="gh: Forbidden (HTTP 403)",
        GH_FAIL_ON="--method DELETE",
    )
    assert proc.returncode == 0
    assert "::warning" in proc.stdout


def test_gh_failure_warns_and_block_still_fails_the_job(tmp_path):
    proc, calls = _run_gh_step(tmp_path, FLAG, GH_FAIL="gh: boom (HTTP 500)")
    assert proc.returncode == 0, "the flag step must not mask or replace the failure"
    assert proc.stdout.count("::warning") >= 2
    assert "label" in proc.stdout
    assert calls, "gh was attempted"
    # The job failure comes from the decision step, which still exits 1.
    assert _run(tmp_path, ENFORCING).returncode == 1


@pytest.mark.parametrize("name", [FLAG, CLEAR])
def test_flag_steps_do_nothing_without_a_pr_number(tmp_path, name):
    proc, calls = _run_gh_step(tmp_path, name, PR_NUMBER="")
    assert proc.returncode == 0
    assert calls == []


def test_comment_body_is_passed_as_a_field_not_interpolated():
    run = _step_by_name(FLAG)["run"]
    assert '-f "body=$body"' in run
    assert "${{" not in run
