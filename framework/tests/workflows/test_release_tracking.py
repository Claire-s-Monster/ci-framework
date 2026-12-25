"""Release tracking labels issues fixed-in-development, then released (#394).

`Closes #N` only fires for merges into the default branch, so issues fixed on
`development` stay unlabelled until a release. scripts/release_tracking.py
labels them `fixed-in-development` on merge (with a hidden sha marker comment)
and swaps to `released` once a tag contains every marker sha. The script is
loaded here by path and driven with an in-memory GitHub fake.
reusable-release-tracking.yml inlines it as the run body of a `shell: python3
{0}` step, so a test pins that body to the standalone file, and structural tests keep the
push-triggered caller free of any checkout and of pull_request_target.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

SCRIPT = Path("scripts/release_tracking.py")
REUSABLE = Path(".github/workflows/reusable-release-tracking.yml")
CALLER = Path(".github/workflows/release-tracking.yml")
RELEASE_PLEASE = Path(".github/workflows/release-please.yml")
STEP_NAME = "Track issue fixes"
PYTHON_SHELL = "python3 {0}"

_spec = importlib.util.spec_from_file_location("release_tracking", SCRIPT)
assert _spec is not None and _spec.loader is not None
rt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rt)

REPO = "Claire-s-Monster/ci-framework"
FIXED = "fixed-in-development"
RELEASED = "released"
SHA = "a" * 40
SHA2 = "b" * 40


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://x", code, "err", {}, None)  # type: ignore[arg-type]


class FakeGitHub:
    """In-memory stand-in for the REST client; records every call."""

    def __init__(self) -> None:
        self.repo = REPO
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.commits: list[str] = []
        self.labels: set[str] = set()
        self.compare: dict[str, str] = {}
        self.pulls: list[dict[str, Any]] = []  # closed PRs, newest update first
        self.latest: str | None = None  # tag of the latest release, if any
        self.next_comment_id = 1
        self.calls: list[tuple[str, str, Any]] = []
        # Called with (method, path) before each request: lets a test land a
        # concurrent run's writes mid-run (#559).
        self.on_request: Callable[[str, str], None] | None = None

    def add_issue(self, num: int, state: str = "open", labels=(), **extra) -> None:
        self.issues[num] = {
            "number": num,
            "state": state,
            "labels": [{"name": n} for n in labels],
            **extra,
        }
        self.comments.setdefault(num, [])

    def request(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if self.on_request is not None:
            self.on_request(method, path)
        if path.startswith("/pulls?"):
            page = int(
                urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["page"][0]
            )
            return self.pulls[(page - 1) * 100 : page * 100]
        parts = path.strip("/").split("/")
        if method == "POST" and path == "/labels":
            if body["name"] in self.labels:
                raise _http_error(422)
            self.labels.add(body["name"])
            return body
        if parts[0] == "compare":
            sha = urllib.parse.unquote(parts[1]).split("...")[0]
            if sha not in self.compare:
                raise _http_error(404)
            return {"status": self.compare[sha]}
        if path == "/releases/latest":
            if self.latest is None:
                raise _http_error(404)
            return {"tag_name": self.latest}
        if method == "DELETE" and parts[:2] == ["issues", "comments"]:
            cid = int(parts[2])
            for comments in self.comments.values():
                comments[:] = [c for c in comments if c.get("id") != cid]
            return None
        num = int(parts[1])
        if num not in self.issues:
            raise _http_error(404)
        issue = self.issues[num]
        if method == "GET":
            return issue
        if method == "PATCH":
            issue.update(state=body["state"], state_reason=body["state_reason"])
            return issue
        if parts[2] == "comments":
            comment = {"id": self.next_comment_id, "body": body["body"]}
            self.next_comment_id += 1
            self.comments[num].append(comment)
            return comment
        names = [x["name"] for x in issue["labels"]]
        if method == "POST":
            names += [n for n in body["labels"] if n not in names]
        else:
            name = urllib.parse.unquote(parts[3])
            if name not in names:
                raise _http_error(404)
            names.remove(name)
        issue["labels"] = [{"name": n} for n in names]
        return None

    def paginate(self, path: str) -> list[Any]:
        self.calls.append(("GET", path, None))
        if path.startswith("/pulls/"):
            return [{"commit": {"message": m}} for m in self.commits]
        if path.startswith("/issues?"):
            return [
                i
                for i in self.issues.values()
                if i["state"] == "closed" and FIXED in [x["name"] for x in i["labels"]]
            ]
        return self.comments[int(path.split("/")[2])]

    def label_names(self, num: int) -> list[str]:
        return [x["name"] for x in self.issues[num]["labels"]]

    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]


def _event(body: str = "", base: str = "development", merged: bool = True) -> dict:
    return {
        "pull_request": {
            "number": 50,
            "title": "fix: thing",
            "body": body,
            "merged": merged,
            "merge_commit_sha": SHA,
            "base": {"ref": base},
        }
    }


def _fixed(gh: FakeGitHub, event: dict) -> int:
    return rt.run_fixed(gh, event, "development", FIXED, RELEASED)


def _released(gh: FakeGitHub, tag: str = "v4.1.0") -> int:
    return rt.run_released(gh, tag, FIXED, RELEASED, "https://github.com")


def _marker_comment(sha: str, pr: int = 50) -> dict:
    return {"body": f"Fixed.\n\n{rt.marker(sha, pr)}"}


def _release_note(tag: str = "v4.1.0") -> dict:
    url = f"https://github.com/{REPO}/releases/tag/{tag}"
    return {"id": 9000, "body": f"Released in [{tag}]({url})."}


# --- closing_refs -----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Closes #3",
        "closes #3",
        "Closed #3",
        "fix #3",
        "fixes #3",
        "Fixed #3",
        "resolve #3",
        "Resolves #3",
        "resolved #3",
        "Fixes: #3",
        "Fixes:  #3",
    ],
)
def test_closing_keywords_match(text):
    assert rt.closing_refs(text, REPO) == {3}


def test_same_repo_full_form_is_included_case_insensitively():
    assert rt.closing_refs("Closes Claire-s-Monster/ci-framework#4", REPO) == {4}
    assert rt.closing_refs("Closes claire-s-monster/CI-Framework#4", REPO) == {4}


def test_other_repo_reference_is_excluded():
    assert rt.closing_refs("Closes other/repo#5", REPO) == set()


@pytest.mark.parametrize("text", ["fixture #6", "prefix#7", "#8", "closes#9"])
def test_non_closing_text_is_not_matched(text):
    assert rt.closing_refs(text, REPO) == set()


def test_multiple_refs_in_one_text():
    text = "Closes #1, fixes #2\nResolves other/repo#9 and resolved #3"
    assert rt.closing_refs(text, REPO) == {1, 2, 3}


# --- markers / is_released --------------------------------------------------


def test_marker_round_trips_through_marker_shas():
    comments = [
        {"body": f"text\n\n{rt.marker(SHA, 50)}"},
        {"body": rt.marker("abc1234", 7)},
    ]
    assert rt.marker_shas(comments) == {SHA, "abc1234"}


def test_marker_shas_ignores_comments_without_body():
    assert rt.marker_shas([{"body": None}, {}, {"body": "no marker here"}]) == set()


def test_is_released_empty_is_false():
    assert rt.is_released({}) is False


def test_is_released_all_contained():
    assert rt.is_released({SHA: "ahead", SHA2: "identical"}) is True


@pytest.mark.parametrize("bad", ["behind", "diverged", None])
def test_is_released_any_uncontained_is_false(bad):
    assert rt.is_released({SHA: "ahead", SHA2: bad}) is False


# --- run_fixed --------------------------------------------------------------


def _fixed_setup() -> FakeGitHub:
    gh = FakeGitHub()
    gh.add_issue(10, labels=[RELEASED])
    gh.add_issue(11)
    gh.commits = ["feat: other\n\nFixes #11"]
    return gh


def test_fixed_labels_comments_and_closes_each_issue():
    gh = _fixed_setup()
    assert _fixed(gh, _event("Closes #10")) == 0
    for num in (10, 11):
        assert len(rt.marker_shas(gh.comments[num])) == 1
        assert rt.marker_shas(gh.comments[num]) == {SHA}
        assert FIXED in gh.label_names(num)
        assert gh.issues[num]["state"] == "closed"
        assert gh.issues[num]["state_reason"] == "completed"
    assert ("DELETE", f"/issues/10/labels/{RELEASED}", None) in gh.calls
    assert ("DELETE", f"/issues/11/labels/{RELEASED}", None) in gh.calls
    assert RELEASED not in gh.label_names(10)
    assert FIXED in gh.labels


def test_fixed_is_idempotent():
    gh = _fixed_setup()
    _fixed(gh, _event("Closes #10"))
    _fixed(gh, _event("Closes #10"))
    assert len(gh.comments[10]) == 1
    assert len(gh.comments[11]) == 1


def test_fixed_already_closed_issue_is_not_patched():
    gh = FakeGitHub()
    gh.add_issue(10, state="closed")
    _fixed(gh, _event("Closes #10"))
    assert not [c for c in gh.calls if c[0] == "PATCH"]
    assert FIXED in gh.label_names(10)


def test_fixed_skips_pull_request_refs():
    gh = FakeGitHub()
    gh.add_issue(10, pull_request={"url": "x"})
    _fixed(gh, _event("Closes #10"))
    assert gh.comments[10] == []
    assert not [c for c in gh.writes() if c[1].startswith("/issues/10")]


def test_fixed_missing_issue_warns_and_continues(capsys):
    gh = FakeGitHub()
    gh.add_issue(11)
    assert _fixed(gh, _event("Closes #10 and fixes #11")) == 0
    assert "::warning" in capsys.readouterr().out
    assert FIXED in gh.label_names(11)


def test_fixed_unmerged_pr_makes_no_api_calls():
    gh = _fixed_setup()
    _fixed(gh, _event("Closes #10", merged=False))
    assert gh.calls == []


def test_fixed_other_base_branch_makes_no_api_calls():
    gh = _fixed_setup()
    _fixed(gh, _event("Closes #10", base="main"))
    assert gh.calls == []


def test_fixed_without_refs_creates_no_label():
    gh = FakeGitHub()
    _fixed(gh, _event("Nothing to close here"))
    assert gh.writes() == []
    assert gh.labels == set()


def _issue_writes(gh: FakeGitHub, num: int) -> list[tuple[str, str, Any]]:
    return [c for c in gh.writes() if c[1].startswith(f"/issues/{num}")]


def test_fixed_rerun_does_not_undo_a_release():
    # The sha's marker is there and released mode has since relabelled the
    # issue: re-running fixed mode for the same merge must not revert it (#559).
    gh = FakeGitHub()
    gh.add_issue(10, state="closed", labels=[RELEASED])
    gh.comments[10] = [_marker_comment(SHA), _release_note()]
    _fixed(gh, _event("Closes #10"))
    assert gh.label_names(10) == [RELEASED]
    assert _issue_writes(gh, 10) == []


def test_fixed_rerun_finishes_when_only_an_older_release_label_is_left():
    # A reopened, already released issue gets a new fix; the run posts the
    # marker, then dies before the label writes. The `released` label left over
    # is the older release's (its note precedes the marker), so the re-run must
    # finish the job rather than read it as "released since".
    gh = FakeGitHub()
    gh.add_issue(10, state="open", labels=[RELEASED])
    gh.comments[10] = [_marker_comment(SHA2), _release_note("v4.0.0")]
    gh.comments[10].append(_marker_comment(SHA))
    _fixed(gh, _event("Closes #10"))
    assert gh.label_names(10) == [FIXED]
    assert gh.issues[10]["state"] == "closed"
    assert len(gh.comments[10]) == 3


def test_fixed_rerun_finishes_a_half_written_label_swap():
    # The run added `fixed` and died before removing `released` (and closing).
    gh = FakeGitHub()
    gh.add_issue(10, state="open", labels=[RELEASED, FIXED])
    gh.comments[10] = [_marker_comment(SHA)]
    _fixed(gh, _event("Closes #10"))
    assert gh.label_names(10) == [FIXED]
    assert gh.issues[10]["state"] == "closed"


def test_fixed_rerun_leaves_a_reopened_issue_open():
    gh = FakeGitHub()
    gh.add_issue(10, state="open", labels=[FIXED])
    gh.comments[10] = [_marker_comment(SHA)]
    _fixed(gh, _event("Closes #10"))
    assert gh.issues[10]["state"] == "open"
    assert _issue_writes(gh, 10) == []


def test_fixed_reapplies_labels_when_marker_has_no_label():
    # A run that died after posting the marker is finished by the next one.
    gh = FakeGitHub()
    gh.add_issue(10)
    gh.comments[10] = [_marker_comment(SHA)]
    _fixed(gh, _event("Closes #10"))
    assert gh.label_names(10) == [FIXED]
    assert gh.issues[10]["state"] == "closed"
    assert len(gh.comments[10]) == 1


def test_fixed_new_fix_supersedes_an_earlier_release():
    gh = FakeGitHub()
    gh.add_issue(10, state="closed", labels=[RELEASED])
    gh.comments[10] = [_marker_comment(SHA2)]
    _fixed(gh, _event("Closes #10"))
    assert gh.label_names(10) == [FIXED]
    assert rt.marker_shas(gh.comments[10]) == {SHA, SHA2}


# --- run_released -----------------------------------------------------------


def _released_issue(gh: FakeGitHub, num: int, *shas: str) -> None:
    gh.add_issue(num, state="closed", labels=[FIXED])
    gh.comments[num] = [_marker_comment(s) for s in shas]


def test_released_relabels_and_comments_when_tag_contains_fix():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "ahead"
    _released(gh)
    assert RELEASED in gh.label_names(10)
    assert FIXED not in gh.label_names(10)
    assert "v4.1.0" in gh.comments[10][-1]["body"]


def test_released_leaves_issue_when_any_fix_is_behind():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA, SHA2)
    gh.compare.update({SHA: "ahead", SHA2: "behind"})
    _released(gh)
    assert gh.label_names(10) == [FIXED]
    assert len(gh.comments[10]) == 2


def test_released_leaves_issue_when_compare_404s():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    _released(gh)
    assert gh.label_names(10) == [FIXED]


def test_released_without_marker_warns_and_leaves_issue(capsys):
    gh = FakeGitHub()
    _released_issue(gh, 10)
    _released(gh)
    assert "::warning" in capsys.readouterr().out
    assert gh.label_names(10) == [FIXED]


def _land_fix_on(gh: FakeGitHub, method: str, prefix: str) -> None:
    """On the first matching request, a fixed-mode run posts a new marker."""

    def hook(m: str, path: str) -> None:
        if m == method and path.startswith(prefix) and gh.on_request is hook:
            gh.on_request = None
            gh.comments[10].append(_marker_comment(SHA2, pr=51))

    gh.on_request = hook


def test_released_skips_when_a_fix_lands_during_the_compare():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "ahead"
    _land_fix_on(gh, "GET", "/compare/")
    _released(gh)
    assert gh.label_names(10) == [FIXED]
    assert not [c for c in _issue_writes(gh, 10) if c[1].endswith("/labels")]
    assert not any("Released in" in (c["body"] or "") for c in gh.comments[10])


def test_released_rolls_back_when_a_fix_lands_during_relabelling():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "ahead"
    _land_fix_on(gh, "DELETE", f"/issues/10/labels/{FIXED}")
    _released(gh)
    assert gh.label_names(10) == [FIXED]
    assert not any("Released in" in (c["body"] or "") for c in gh.comments[10])


def test_released_rollback_deletes_its_release_note():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "ahead"
    _land_fix_on(gh, "DELETE", f"/issues/10/labels/{FIXED}")
    _released(gh)
    assert ("DELETE", "/issues/comments/1", None) in gh.calls


def test_released_note_precedes_the_label_swap():
    # A run that fails after the note still leaves `fixed`, so a re-run
    # selects the issue again and retries the swap.
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "ahead"
    _released(gh)
    paths = [c[1] for c in _issue_writes(gh, 10)]
    assert paths == [
        "/issues/10/comments",
        "/issues/10/labels",
        f"/issues/10/labels/{FIXED}",
    ]


def test_released_retries_after_the_note_failed():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "ahead"

    def fail_note(method: str, path: str) -> None:
        if method == "POST" and path == "/issues/10/comments":
            gh.on_request = None
            raise _http_error(502)

    gh.on_request = fail_note
    with pytest.raises(urllib.error.HTTPError):
        _released(gh)
    assert gh.label_names(10) == [FIXED]
    _released(gh)
    assert gh.label_names(10) == [RELEASED]
    notes = [c for c in gh.comments[10] if c["body"].startswith("Released in")]
    assert len(notes) == 1


def test_released_rerun_reuses_an_existing_note():
    # The note was posted, then the run died before the swap.
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.comments[10].append(_release_note())
    gh.compare[SHA] = "ahead"
    _released(gh)
    assert gh.label_names(10) == [RELEASED]
    assert len(gh.comments[10]) == 2
    assert not [c for c in _issue_writes(gh, 10) if c[1] == "/issues/10/comments"]


def test_released_url_quotes_the_tag():
    gh = FakeGitHub()
    _released_issue(gh, 10, SHA)
    gh.compare[SHA] = "identical"
    _released(gh, tag="v1/2 x")
    body = gh.comments[10][-1]["body"]
    assert f"https://github.com/{REPO}/releases/tag/v1%2F2%20x" in body


# --- sync with the reusable workflow ---------------------------------------


def _track_step() -> dict:
    doc = yaml.safe_load(REUSABLE.read_text())
    steps = doc["jobs"]["track"]["steps"]
    return next(s for s in steps if s.get("name") == STEP_NAME)


def _inline_script() -> str:
    """Run body of the track step: the Python program itself."""
    step = _track_step()
    assert step.get("shell") == PYTHON_SHELL, (
        "the track step must use `shell: python3 {0}`; a bash run over ~8 KB "
        "deadlocks actionlint 1.7.7"
    )
    return step["run"]


def test_track_step_runs_under_python_shell():
    assert _track_step().get("shell") == "python3 {0}"


def test_inline_script_extraction_is_not_vacuous():
    body = _inline_script()
    assert body.strip()
    assert "def run_released" in body


def test_inline_script_matches_standalone_script():
    assert _inline_script().encode("utf-8") == SCRIPT.read_bytes()


def test_step_passes_inputs_via_env_only():
    doc = yaml.safe_load(REUSABLE.read_text())
    step = next(s for s in doc["jobs"]["track"]["steps"] if s.get("name") == STEP_NAME)
    assert step["env"]["RELEASE_TAG"] == "${{ inputs.tag }}"
    assert step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert "${{" not in step["run"]


# --- structure --------------------------------------------------------------


def _caller() -> dict:
    assert CALLER.is_file(), f"{CALLER} not found"
    doc = yaml.safe_load(CALLER.read_text())
    assert isinstance(doc, dict) and doc["jobs"], f"{CALLER} did not parse"
    return doc


def _caller_triggers() -> dict:
    doc = _caller()
    return doc.get(True) or doc["on"]  # PyYAML parses a bare `on` key as True


@pytest.mark.parametrize("path", [CALLER, REUSABLE])
def test_no_checkout_in_release_tracking_workflows(path):
    assert path.is_file(), f"{path} not found"
    doc = yaml.safe_load(path.read_text())
    steps = [s for job in doc["jobs"].values() for s in job.get("steps", [])]
    assert steps, f"no steps parsed from {path}"
    for step in steps:
        assert "actions/checkout" not in str(step.get("uses", ""))


def test_caller_triggers_on_push_to_development():
    trigger = _caller_triggers()
    assert trigger["push"]["branches"] == ["development"]
    assert "workflow_dispatch" in trigger


def test_caller_does_not_use_pull_request_target():
    # GitHub's default policy blocks it on public repos (startup_failure).
    assert "pull_request_target" not in _caller_triggers()
    assert "pull_request_target" not in str(_caller()["jobs"])


def test_caller_permissions_stay_minimal():
    doc = _caller()
    assert doc["permissions"] == {"contents": "read"}
    fixed = doc["jobs"]["fixed"]
    assert fixed["permissions"] == {
        "contents": "read",
        "issues": "write",
        "pull-requests": "read",
    }
    assert doc["jobs"]["resolve"]["permissions"] == {
        "contents": "read",
        "pull-requests": "read",
    }


def test_caller_resolves_pr_and_passes_it_to_fixed_mode():
    doc = _caller()
    resolve = doc["jobs"]["resolve"]
    run = next(s for s in resolve["steps"] if s.get("id") == "pr")["run"]
    assert "commits/${SHA}/pulls" in run
    assert "merged_at != null" in run
    assert ".base.ref == $base" in run
    assert 'number=${number}" >> "${GITHUB_OUTPUT}"' in run
    # No pipeline into jq: without pipefail a failed gh call would look like
    # a direct push (empty number).
    assert 'pulls=$(gh api "repos/${REPO}/commits/${SHA}/pulls")' in run
    assert not any(
        "gh api" in ln and "|" in ln
        for ln in run.splitlines()
        if not ln.lstrip().startswith("#")
    )
    assert resolve["outputs"]["pr-number"] == "${{ steps.pr.outputs.number }}"
    assert "${{" not in run
    fixed = doc["jobs"]["fixed"]
    assert fixed["needs"] == "resolve"
    assert fixed["with"]["pr-number"] == "${{ needs.resolve.outputs.pr-number }}"
    assert "pr-number != ''" in fixed["if"]


# --- resolver step, executed (#562) ----------------------------------------
#
# The resolve step's bash is run for real under `bash -e` (the runner's default
# shell) with a stub `gh` on PATH, so a logic break that keeps the asserted
# substrings above (jq precedence, an inverted base test) still fails here.

GH_STUB = """#!/usr/bin/env bash
# Stub gh: replays canned responses in call order; the last one repeats.
n=$(( $(cat "${STUB_DIR}/count") + 1 ))
printf '%s\\n' "${n}" > "${STUB_DIR}/count"
printf '%s\\n' "$*" >> "${STUB_DIR}/args"
total=$(cat "${STUB_DIR}/total")
if [ "${n}" -gt "${total}" ]; then n="${total}"; fi
cat "${STUB_DIR}/${n}.out"
exit "$(cat "${STUB_DIR}/${n}.code")"
"""

needs_bash_and_jq = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("jq") is None,
    reason="the resolver harness needs bash and jq on PATH",
)


def _resolver_run() -> str:
    resolve = _caller()["jobs"]["resolve"]
    return next(s for s in resolve["steps"] if s.get("id") == "pr")["run"]


def _pull(number: int, base: str = "development", merged: bool = True) -> dict:
    merged_at = "2026-12-01T00:00:00Z" if merged else None
    return {"number": number, "merged_at": merged_at, "base": {"ref": base}}


def _run_resolver(
    tmp_path: Path, responses: list[tuple[int, Any]], script: str | None = None
) -> tuple[subprocess.CompletedProcess[str], str, list[str]]:
    """Run the resolver under `bash -e` against a stub `gh`.

    ``responses`` holds one (exit code, JSON payload or raw text) per gh call;
    the last repeats. Returns the process, the GITHUB_OUTPUT text and the
    argument line of every gh call.
    """
    stub, bindir = tmp_path / "stub", tmp_path / "bin"
    stub.mkdir(parents=True)
    bindir.mkdir()
    for i, (code, payload) in enumerate(responses, 1):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        (stub / f"{i}.out").write_text(f"{text}\n")
        (stub / f"{i}.code").write_text(f"{code}\n")
    (stub / "total").write_text(f"{len(responses)}\n")
    (stub / "count").write_text("0\n")
    gh = bindir / "gh"
    gh.write_text(GH_STUB)
    gh.chmod(0o755)
    step = tmp_path / "resolve.sh"
    step.write_text(_resolver_run() if script is None else script)
    output = tmp_path / "github_output"
    output.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
        "STUB_DIR": str(stub),
        "GITHUB_OUTPUT": str(output),
        "REPO": REPO,
        "SHA": SHA,
        "BASE": "development",
        "RESOLVE_DELAY": "0",
    }
    proc = subprocess.run(
        ["bash", "-e", str(step)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    args = stub / "args"
    calls = args.read_text().splitlines() if args.exists() else []
    return proc, output.read_text(), calls


@needs_bash_and_jq
@pytest.mark.parametrize(
    ("pulls", "expected"),
    [
        pytest.param([_pull(7)], "7", id="merged-to-development"),
        pytest.param(
            [_pull(8, base="main"), _pull(9, merged=False), _pull(7)],
            "7",
            id="development-pr-among-others",
        ),
        pytest.param([_pull(7), _pull(6)], "7", id="first-of-several"),
        pytest.param([_pull(8, base="main")], "", id="merged-to-other-base"),
        pytest.param([_pull(9, merged=False)], "", id="unmerged"),
        pytest.param([], "", id="empty"),
    ],
)
def test_resolver_emits_the_merged_development_pr(tmp_path, pulls, expected):
    proc, output, calls = _run_resolver(tmp_path, [(0, pulls)])
    assert proc.returncode == 0, proc.stderr
    assert output == f"number={expected}\n"
    assert calls[0] == f"api repos/{REPO}/commits/{SHA}/pulls"
    assert ("::notice" in proc.stdout) is (expected == "")


@needs_bash_and_jq
def test_resolver_fails_when_gh_fails(tmp_path):
    # A failed lookup must fail the job, never pass as a direct push.
    proc, output, calls = _run_resolver(tmp_path, [(1, "")])
    assert proc.returncode != 0
    assert output == ""
    assert calls


@needs_bash_and_jq
@pytest.mark.parametrize(
    ("needle", "mutant", "pulls"),
    [
        pytest.param(
            ".base.ref == $base", ".base.ref != $base", [_pull(7)], id="inverted-base"
        ),
        pytest.param(
            "merged_at != null and ", "", [_pull(9, merged=False)], id="no-merged-test"
        ),
    ],
)
def test_resolver_harness_detects_logic_breaks(tmp_path, needle, mutant, pulls):
    # Self-test: the harness must tell a broken resolver from the real one.
    run = _resolver_run()
    assert needle in run
    real = _run_resolver(tmp_path / "real", [(0, pulls)])[1]
    mutated = run.replace(needle, mutant)
    broken = _run_resolver(tmp_path / "mutant", [(0, pulls)], mutated)[1]
    assert real != broken


def test_caller_concurrency_never_drops_a_run():
    # A group keeps one pending run and cancels the displaced one. Per-ref
    # groups would lose a push's tracking; a group shared by the daily sweep and
    # tagged dispatches on one default-branch SHA would let one replace another.
    # So the group is per event, per tag and per SHA.
    conc = _caller()["concurrency"]
    assert conc["group"] == (
        "release-tracking-${{ github.event_name }}-${{ inputs.tag }}-${{ github.sha }}"
    )
    assert conc["cancel-in-progress"] is False


def test_reusable_accepts_pr_number_input():
    doc = yaml.safe_load(REUSABLE.read_text())
    inputs = (doc.get(True) or doc["on"])["workflow_call"]["inputs"]
    assert inputs["pr-number"]["default"] == ""
    assert "inputs.pr-number != ''" in doc["jobs"]["track"]["if"]


# --- load_event -------------------------------------------------------------


def test_load_event_fetches_pr_when_number_given():
    gh = FakeGitHub()
    pr = {"number": 50, "merged": True}
    gh.request = lambda method, path, body=None: (
        pr if (method, path) == ("GET", "/pulls/50") else None
    )
    assert rt.load_event(gh, "50", "") == {"pull_request": pr}


def test_load_event_reads_event_file_without_number(tmp_path):
    path = tmp_path / "event.json"
    path.write_text('{"pull_request": {"number": 7}}')
    assert rt.load_event(FakeGitHub(), "", str(path)) == {"pull_request": {"number": 7}}


def test_load_event_rejects_non_numeric_pr_number():
    with pytest.raises(ValueError):
        rt.load_event(FakeGitHub(), "50/../x", "")


# --- catch-up sweep (#560) --------------------------------------------------

CUTOFF = "2026-12-17T00:00:00Z"


def _listed_pr(
    number: int,
    body: str,
    sha: str = SHA,
    merged_at: str | None = "2026-12-20T00:00:00Z",
    updated_at: str = "2026-12-20T00:00:00Z",
) -> dict:
    return {
        "number": number,
        "title": "fix: thing",
        "body": body,
        "merge_commit_sha": sha,
        "merged_at": merged_at,
        "updated_at": updated_at,
        "base": {"ref": "development"},
    }


def test_sweep_cutoff_counts_whole_days_back_in_utc():
    now = rt.datetime(2026, 12, 24, 12, 30, tzinfo=rt.UTC)
    assert rt.sweep_cutoff("7", now) == "2026-12-17T12:30:00Z"


@pytest.mark.parametrize("days", ["0", "-1", "x", "1.5"])
def test_sweep_cutoff_rejects_bad_windows(days):
    with pytest.raises(ValueError):
        rt.sweep_cutoff(days, rt.datetime.now(rt.UTC))


def test_merged_since_filters_and_stops_at_the_cutoff_page():
    gh = FakeGitHub()
    recent = [_listed_pr(n, "") for n in range(100)]
    recent[0]["merged_at"] = None  # closed unmerged
    recent[1]["merged_at"] = "2026-12-01T00:00:00Z"  # merged before the window
    stale = "2026-11-01T00:00:00Z"
    old = [
        _listed_pr(n, "", merged_at=stale, updated_at=stale) for n in range(100, 250)
    ]
    gh.pulls = recent + old
    found = rt.merged_since(gh, "development", CUTOFF)
    assert [p["number"] for p in found] == list(range(2, 100))
    pages = [c[1] for c in gh.calls if c[1].startswith("/pulls?")]
    assert len(pages) == 2  # page 2 reaches past the cutoff; page 3 is never read
    assert "base=development" in pages[0]
    assert "sort=updated&direction=desc" in pages[0]


def _sweep_setup() -> FakeGitHub:
    gh = FakeGitHub()
    gh.add_issue(10)  # merge missed by the push trigger
    gh.add_issue(11, state="closed", labels=[FIXED])  # already tracked
    gh.comments[11] = [_marker_comment(SHA2, pr=61)]
    gh.add_issue(12)
    gh.pulls = [
        _listed_pr(60, "Closes #10"),
        _listed_pr(61, "Fixes #11", sha=SHA2),
        _listed_pr(62, "Closes #12", merged_at=None),
    ]
    return gh


def _sweep(gh: FakeGitHub) -> int:
    return rt.run_sweep(
        gh, CUTOFF, "development", FIXED, RELEASED, "https://github.com"
    )


def test_sweep_releases_a_missed_merge_already_in_the_latest_release():
    # The merge was missed by the push trigger and shipped in v4.1.0 before the
    # sweep caught it up: it must end `released`, not `fixed-in-development`.
    gh = _sweep_setup()
    gh.latest = "v4.1.0"
    gh.compare[SHA] = "ahead"
    _sweep(gh)
    assert gh.label_names(10) == [RELEASED]
    assert "v4.1.0" in gh.comments[10][-1]["body"]
    assert gh.label_names(11) == [FIXED]  # SHA2 is not in the release


def test_sweep_without_a_release_only_tracks():
    gh = _sweep_setup()
    gh.compare[SHA] = "ahead"
    _sweep(gh)
    assert gh.label_names(10) == [FIXED]
    assert not [c for c in gh.calls if c[1].startswith("/compare/")]


def test_sweep_tracks_missed_merges_only():
    gh = _sweep_setup()
    assert _sweep(gh) == 0
    assert rt.marker_shas(gh.comments[10]) == {SHA}
    assert gh.label_names(10) == [FIXED]
    assert gh.issues[10]["state"] == "closed"
    assert _issue_writes(gh, 11) == []
    assert _issue_writes(gh, 12) == []  # PR 62 never merged


def test_sweep_is_idempotent():
    gh = _sweep_setup()
    _sweep(gh)
    gh.calls.clear()
    _sweep(gh)
    assert [c for c in gh.writes() if c[1].startswith("/issues/")] == []


@needs_bash_and_jq
def test_resolver_retries_an_empty_answer(tmp_path):
    proc, output, calls = _run_resolver(tmp_path, [(0, []), (0, [_pull(7)])])
    assert proc.returncode == 0, proc.stderr
    assert output == "number=7\n"
    assert len(calls) == 2
    assert "::notice" not in proc.stdout


@needs_bash_and_jq
def test_resolver_retries_a_failed_call(tmp_path):
    proc, output, calls = _run_resolver(tmp_path, [(1, ""), (0, [_pull(7)])])
    assert proc.returncode == 0, proc.stderr
    assert output == "number=7\n"
    assert len(calls) == 2


@needs_bash_and_jq
def test_resolver_retries_are_bounded(tmp_path):
    proc, output, calls = _run_resolver(tmp_path, [(0, [])])
    assert proc.returncode == 0, proc.stderr
    assert output == "number=\n"
    assert len(calls) == 5
    proc, output, calls = _run_resolver(tmp_path / "failing", [(1, "")])
    assert proc.returncode != 0
    assert output == ""
    assert len(calls) == 5


def test_caller_sweeps_on_schedule_and_tagless_dispatch():
    doc = _caller()
    trigger = _caller_triggers()
    assert trigger["schedule"][0]["cron"]
    assert trigger["workflow_dispatch"]["inputs"]["tag"]["required"] is False
    sweep = doc["jobs"]["sweep"]
    assert sweep["uses"] == "./.github/workflows/reusable-release-tracking.yml"
    assert int(sweep["with"]["sweep-days"]) >= 1
    assert "github.event_name == 'schedule'" in sweep["if"]
    assert "inputs.tag == ''" in sweep["if"]
    assert sweep["permissions"] == doc["jobs"]["fixed"]["permissions"]
    assert "inputs.tag != ''" in doc["jobs"]["released"]["if"]


def test_reusable_accepts_sweep_days_input():
    doc = yaml.safe_load(REUSABLE.read_text())
    inputs = (doc.get(True) or doc["on"])["workflow_call"]["inputs"]
    assert inputs["sweep-days"]["default"] == ""
    assert "inputs.sweep-days != ''" in doc["jobs"]["track"]["if"]
    assert _track_step()["env"]["SWEEP_DAYS"] == "${{ inputs.sweep-days }}"


def test_release_please_calls_release_tracking_with_tag_name():
    doc = yaml.safe_load(RELEASE_PLEASE.read_text())
    job = doc["jobs"]["release-tracking"]
    assert job["needs"] == "release-please"
    assert "release_created == 'true'" in job["if"]
    assert job["with"]["tag"] == "${{ needs.release-please.outputs.tag_name }}"
    assert job["permissions"]["issues"] == "write"
