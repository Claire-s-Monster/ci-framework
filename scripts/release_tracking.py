#!/usr/bin/env python3
"""Track issue fixes from the development branch through to a release tag (#394).

Two modes, chosen by RELEASE_TAG:

- unset or empty (fixed mode): run on a pull request merged into the
  development branch. Every same-repo issue named by a closing keyword in the
  PR title, body or commit messages is labelled ``fixed-in-development``, gets
  a comment carrying a hidden marker with the merge sha, and is closed as
  completed.
- set (released mode): run after a release is created. Every closed issue
  labelled ``fixed-in-development`` whose marker shas are all contained in the
  tag is relabelled ``released`` and told which tag shipped it.

With SWEEP_DAYS set (and no RELEASE_TAG), fixed mode runs for every PR merged
into the development branch in that many days: a catch-up for merges the push
trigger missed (#560). Released mode then runs against the latest release.

Standard library only, so the reusable workflow can run this as an inline
`shell: python3 {0}` step without checking out ci-framework. The step body in
.github/workflows/reusable-release-tracking.yml must stay byte-identical to
this file (enforced by framework/tests/workflows/test_release_tracking.py).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

MARKER_RE = re.compile(r"<!-- release-tracking: fixed-in=([0-9a-f]{7,40}) pr=(\d+) -->")
KEYWORD_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b:?\s+"
    r"(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<num>\d+)\b",
    re.IGNORECASE,
)
CONTAINED = ("ahead", "identical")
FIXED_COMMENT = (
    "Fixed on `{branch}` by #{pr} (merge {sha}).\n\n"
    "**Not yet in a tagged release.** This issue is relabelled `{released}` "
    "once a release tag contains the fix.\n\n{marker}"
)
RELEASED_COMMENT = "Released in [{tag}]({url})."
RELEASE_NOTE_RE = re.compile(r"Released in \[")


class Client(Protocol):
    repo: str

    def request(self, method: str, path: str, body: Any = None) -> Any: ...

    def paginate(self, path: str) -> list[Any]: ...


class GitHub:
    """Minimal GitHub REST client for one repository."""

    def __init__(self, token: str, repo: str, api: str) -> None:
        if not api.startswith("https://"):
            raise ValueError(f"refusing non-https API URL: {api}")
        self.token = token
        self.repo = repo
        self.api = api.rstrip("/")

    def request(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(  # noqa: S310 - https enforced in __init__
            f"{self.api}/repos/{self.repo}{path}", data=data, method=method
        )
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # nosec B310
            raw = resp.read()
        return json.loads(raw) if raw else None

    def paginate(self, path: str) -> list[Any]:
        sep = "&" if "?" in path else "?"
        items: list[Any] = []
        page = 1
        while True:
            batch = self.request("GET", f"{path}{sep}per_page=100&page={page}")
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1


def closing_refs(text: str, repo: str) -> set[int]:
    """Issue numbers in ``repo`` named by a GitHub closing keyword in ``text``."""
    refs = set()
    for match in KEYWORD_RE.finditer(text):
        other = match.group("repo")
        if other is None or other.lower() == repo.lower():
            refs.add(int(match.group("num")))
    return refs


def marker(sha: str, pr: int) -> str:
    return f"<!-- release-tracking: fixed-in={sha} pr={pr} -->"


def marker_shas(comments: list[dict[str, Any]]) -> set[str]:
    return {
        m.group(1) for c in comments for m in MARKER_RE.finditer(c.get("body") or "")
    }


def is_released(statuses: dict[str, str | None]) -> bool:
    """True when every fix sha is contained in the tag.

    ``statuses`` maps each marker sha to the compare status of
    ``{sha}...{tag}``. ``ahead`` or ``identical`` means the tag contains the
    sha; None means the sha could not be compared.
    """
    return bool(statuses) and all(s in CONTAINED for s in statuses.values())


def _ignore(err: urllib.error.HTTPError, *codes: int) -> None:
    if err.code not in codes:
        raise err


def ensure_label(gh: Client, name: str, color: str, description: str) -> None:
    try:
        gh.request(
            "POST",
            "/labels",
            {"name": name, "color": color, "description": description},
        )
    except urllib.error.HTTPError as err:
        _ignore(err, 422)  # already exists


def remove_label(gh: Client, number: int, name: str) -> None:
    try:
        gh.request("DELETE", f"/issues/{number}/labels/{urllib.parse.quote(name)}")
    except urllib.error.HTTPError as err:
        _ignore(err, 404)  # not applied


def run_fixed(
    gh: Client, event: dict[str, Any], branch: str, fixed: str, released: str
) -> int:
    pr = event.get("pull_request") or {}
    if not pr.get("merged") or (pr.get("base") or {}).get("ref") != branch:
        print(f"Not a pull request merged into {branch}; nothing to do.")
        return 0
    number = pr["number"]
    sha = pr["merge_commit_sha"]
    texts = [pr.get("title") or "", pr.get("body") or ""]
    texts += [c["commit"]["message"] for c in gh.paginate(f"/pulls/{number}/commits")]
    issues = sorted(closing_refs("\n".join(texts), gh.repo))
    if not issues:
        print(f"PR #{number} names no issues to close.")
        return 0
    ensure_label(
        gh, fixed, "fbca04", "Fixed on the development branch, not yet released"
    )
    for num in issues:
        track_issue(gh, num, number, sha, branch, fixed, released)
    return 0


def track_issue(
    gh: Client, num: int, pr: int, sha: str, branch: str, fixed: str, released: str
) -> None:
    """Mark issue ``num`` fixed by merge ``sha`` of PR ``pr``.

    The marker comment is posted before the labels are written: released mode
    re-reads the markers after its own label writes, so a marker posted before
    that re-read makes it roll back, and one posted after it means these label
    writes land last (#559). Once this sha's marker exists and the issue is
    fully tracked (see ``is_tracked``), it is left alone, so a re-run never
    undoes a later release or re-closes an issue someone reopened. Any other
    state is a run that stopped part-way, and the writes are finished.
    """
    try:
        issue = gh.request("GET", f"/issues/{num}")
    except urllib.error.HTTPError as err:
        _ignore(err, 404, 410)
        print(f"::warning title=release-tracking::#{num} not found; skipping.")
        return
    if "pull_request" in issue:
        print(f"#{num} is a pull request; skipping.")
        return
    labels = {x["name"] for x in issue.get("labels") or []}
    comments = gh.paginate(f"/issues/{num}/comments")
    if sha in marker_shas(comments):
        if is_tracked(comments, sha, labels, fixed, released):
            print(f"#{num}: already tracked for {sha}; nothing to do.")
            return
    else:
        body = FIXED_COMMENT.format(
            branch=branch, pr=pr, sha=sha, released=released, marker=marker(sha, pr)
        )
        gh.request("POST", f"/issues/{num}/comments", {"body": body})
    gh.request("POST", f"/issues/{num}/labels", {"labels": [fixed]})
    remove_label(gh, num, released)  # a new, unreleased fix supersedes it
    if issue.get("state") != "closed":
        gh.request(
            "PATCH",
            f"/issues/{num}",
            {"state": "closed", "state_reason": "completed"},
        )
    print(f"#{num}: labelled {fixed} (fixed by #{pr}, {sha}).")


def is_tracked(
    comments: list[dict[str, Any]],
    sha: str,
    labels: set[str],
    fixed: str,
    released: str,
) -> bool:
    """True when an issue carrying ``sha``'s marker needs no more writes.

    Labelled ``fixed`` alone, or ``released`` alone with a release note posted
    after the marker (a release has shipped the fix since). A ``released``
    label with no later note belongs to an older release this fix supersedes,
    and both labels at once are a label swap that stopped part-way.
    """
    ours = labels & {fixed, released}
    if ours == {fixed}:
        return True
    if ours != {released}:
        return False
    first = next(i for i, c in enumerate(comments) if sha in marker_shas([c]))
    return any(
        RELEASE_NOTE_RE.match(c.get("body") or "") for c in comments[first + 1 :]
    )


def compare_status(gh: Client, sha: str, tag: str) -> str | None:
    try:
        result = gh.request(
            "GET", f"/compare/{sha}...{urllib.parse.quote(tag, safe='')}"
        )
    except urllib.error.HTTPError as err:
        _ignore(err, 404)
        return None
    return result.get("status")


def run_released(gh: Client, tag: str, fixed: str, released: str, server: str) -> int:
    issues = gh.paginate(f"/issues?state=closed&labels={urllib.parse.quote(fixed)}")
    ensure_label(gh, released, "0e8a16", "Fix is contained in a tagged release")
    for issue in issues:
        if "pull_request" in issue:
            continue
        num = issue["number"]
        shas = issue_markers(gh, num)
        if not shas:
            print(
                f"::warning title=release-tracking::#{num} has no fix marker; skipping."
            )
            continue
        statuses = {sha: compare_status(gh, sha, tag) for sha in sorted(shas)}
        if not is_released(statuses):
            print(f"#{num}: not every fix is in {tag} ({statuses}).")
            continue
        release_issue(gh, num, shas, tag, fixed, released, server)
    return 0


def issue_markers(gh: Client, num: int) -> set[str]:
    return marker_shas(gh.paginate(f"/issues/{num}/comments"))


def release_issue(
    gh: Client,
    num: int,
    shas: set[str],
    tag: str,
    fixed: str,
    released: str,
    server: str,
) -> None:
    """Swap issue ``num`` from ``fixed`` to ``released``, decided on ``shas``.

    A fixed-mode run can post a new marker while the compares run or while the
    labels are written (#559). The markers are re-read before the label writes
    (changed: skip) and after them (changed: roll back and delete the release
    note), so an issue with a newer, unreleased fix always ends labelled
    ``fixed``. The note is posted before the swap, and a re-run reuses an
    existing note for the tag: a run that stops part-way leaves ``fixed``, so
    the next run selects the issue again and finishes it.
    """
    note = "::notice title=release-tracking::"
    comments = gh.paginate(f"/issues/{num}/comments")
    if marker_shas(comments) != shas:
        print(f"{note}#{num}: fix markers changed during the check; skipping.")
        return
    url = f"{server}/{gh.repo}/releases/tag/{urllib.parse.quote(tag, safe='')}"
    body = RELEASED_COMMENT.format(tag=tag, url=url)
    posted = next((c for c in comments if c.get("body") == body), None)
    if posted is None:
        posted = gh.request("POST", f"/issues/{num}/comments", {"body": body})
    gh.request("POST", f"/issues/{num}/labels", {"labels": [released]})
    remove_label(gh, num, fixed)
    if issue_markers(gh, num) != shas:
        gh.request("POST", f"/issues/{num}/labels", {"labels": [fixed]})
        remove_label(gh, num, released)
        gh.request("DELETE", f"/issues/comments/{posted['id']}")
        print(f"{note}#{num}: a new fix landed while relabelling; rolled back.")
        return
    print(f"#{num}: released in {tag}.")


def sweep_cutoff(days: str, now: datetime) -> str:
    """ISO-8601 UTC instant ``days`` whole days before ``now``."""
    count = int(days)
    if count < 1:
        raise ValueError(f"sweep window must be at least 1 day, got {days!r}")
    return (now - timedelta(days=count)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def merged_since(gh: Client, branch: str, cutoff: str) -> list[dict[str, Any]]:
    """Pull requests merged into ``branch`` at or after ``cutoff``.

    Pages through closed PRs, most recently updated first, and stops after the
    first page reaching past the cutoff: a PR is never updated before it merged.
    """
    base = urllib.parse.quote(branch, safe="")
    path = f"/pulls?state=closed&base={base}&sort=updated&direction=desc&per_page=100"
    found: list[dict[str, Any]] = []
    page = 1
    while True:
        batch = gh.request("GET", f"{path}&page={page}")
        found += [p for p in batch if (p.get("merged_at") or "") >= cutoff]
        if len(batch) < 100 or (batch[-1].get("updated_at") or "") < cutoff:
            return found
        page += 1


def latest_release(gh: Client) -> str:
    """Tag of the latest (non-draft, non-prerelease) release, or ``""``."""
    try:
        return gh.request("GET", "/releases/latest")["tag_name"]
    except urllib.error.HTTPError as err:
        _ignore(err, 404)  # no release yet
        return ""


def run_sweep(
    gh: Client, cutoff: str, branch: str, fixed: str, released: str, server: str
) -> int:
    """Fixed mode for every PR merged into ``branch`` since ``cutoff`` (#560).

    Catches up merges a push-triggered caller missed: a commit-to-PR lookup
    that was still empty, or a merge made with GITHUB_TOKEN, which starts no
    push workflow. Already tracked issues are left alone by track_issue.
    A caught-up merge can already be in a release tracked before the sweep saw
    it, so released mode then runs against the latest release; it also retries
    any swap a released-mode run left unfinished.
    """
    prs = sorted(merged_since(gh, branch, cutoff), key=lambda p: p["merged_at"])
    print(f"Sweeping {len(prs)} PR(s) merged into {branch} since {cutoff}.")
    for pr in prs:
        # The list endpoint carries merged_at but no `merged` flag.
        run_fixed(gh, {"pull_request": {**pr, "merged": True}}, branch, fixed, released)
    tag = latest_release(gh)
    if not tag:
        print("No release yet; nothing to reconcile.")
        return 0
    print(f"Reconciling {fixed} issues against the latest release, {tag}.")
    return run_released(gh, tag, fixed, released, server)


def load_event(gh: Client, pr_number: str, event_path: str) -> dict[str, Any]:
    """Event payload for fixed mode.

    With ``pr_number`` (a push-triggered caller resolved the merged PR), the PR
    is fetched from the API; otherwise the pull_request event file is read.
    """
    if pr_number:
        return {"pull_request": gh.request("GET", f"/pulls/{int(pr_number)}")}
    with open(event_path, encoding="utf-8") as fh:
        return json.load(fh)


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    gh = GitHub(
        os.environ["GITHUB_TOKEN"],
        repo,
        os.environ.get("GITHUB_API_URL") or "https://api.github.com",
    )
    # `or` rather than a get() default: workflow inputs arrive as empty strings.
    fixed = os.environ.get("FIXED_LABEL") or "fixed-in-development"
    released = os.environ.get("RELEASED_LABEL") or "released"
    tag = os.environ.get("RELEASE_TAG") or ""
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    if tag:
        return run_released(gh, tag, fixed, released, server)
    branch = os.environ.get("DEVELOPMENT_BRANCH") or "development"
    sweep_days = os.environ.get("SWEEP_DAYS") or ""
    if sweep_days:
        cutoff = sweep_cutoff(sweep_days, datetime.now(UTC))
        return run_sweep(gh, cutoff, branch, fixed, released, server)
    event = load_event(
        gh, os.environ.get("PR_NUMBER") or "", os.environ.get("GITHUB_EVENT_PATH") or ""
    )
    return run_fixed(gh, event, branch, fixed, released)


if __name__ == "__main__":
    sys.exit(main())
