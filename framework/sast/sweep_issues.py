#!/usr/bin/env python3
"""Turn a whole-repo Semgrep JSON report into deduplicated GitHub issues.

One issue per finding, identified by a fingerprint of the rule id, the file path
and the whitespace-normalised matched source (never line numbers, so a finding
survives code moving within a file). The fingerprint is embedded in the issue
body as a hidden marker ``<!-- sast-sweep: fp=<hex> rule=<id> -->``.

Per sweep:

- nothing is synced when the scanned sha is no longer the head of the scanned
  branch (HEAD_REF), so an older run cannot overwrite a newer one's results;
- a fingerprint with no labelled issue gets a new issue (capped by
  SWEEP_MAX_NEW; the overflow is reported and picked up by a later sweep);
- an OPEN issue is edited only when its body would change other than in the
  per-sweep sha (the last-seen sha and permalink are ignored in the compare);
- a CLOSED issue stays closed (closing means triaged or false positive), unless
  the sweep itself closed it as fixed (hidden auto-closed marker AND the last
  close event is the sweep's own): that one is reopened if the finding is
  detected again;
- an OPEN issue whose fingerprint is absent is closed as completed when
  SWEEP_CLOSE_FIXED is true, after re-reading it; it is left alone if a person
  closed or changed it since the listing (any triage field, not only
  updated_at), or reopened it after an auto-close;
- the "Not detected" closure notice is tracked by a hidden pending marker until
  it is posted, so a failed comment is retried by a later sweep, once; only the
  sweep's own notice made after the latest close counts as posted, and the
  marker is cleared from a fresh read of the body;
- identical matches in one file get distinct occurrence ids, one issue each;
- issues without the marker are never touched.

GitHub API calls are retried with bounded backoff on rate limits (403/429 with
Retry-After or an exhausted x-ratelimit-remaining) and, for GET and PATCH only,
on 5xx and transport errors (connection reset, timeout); a POST is never resent
after either because it may already have been applied.

Finding text is untrusted: it is never passed to a shell, is length-capped, and
has HTML comment delimiters stripped so it cannot forge a marker.

Standard library only; run as ``python3 -I`` so no package import is needed.
Exit status is non-zero only for API or report-parse errors, never for findings.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

MARKER_RE = re.compile(r"<!-- sast-sweep: fp=([0-9a-f]{16}) rule=([\w./-]{1,300}) -->")
RULE_SAFE_RE = re.compile(r"[^\w./-]")
AUTO_CLOSED_MARKER = "<!-- sast-sweep: auto-closed -->"
NOTICE_PENDING_MARKER = "<!-- sast-sweep: notice-pending -->"
NOTICE_MARKER = "<!-- sast-sweep: closure-notice -->"
DEFAULT_LABEL = "sast-sweep"
SNIPPET_MAX = 2000
MESSAGE_MAX = 1000
PATH_MAX = 300
TITLE_MAX = 256  # GitHub rejects issue titles longer than 256 characters
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "Finding from the scheduled SAST sweep"
NO_SOURCE = ("", "requires login")
# Retry policy for GitHub API calls. A wait longer than MAX_WAIT is not slept
# through (the job has a 30 minute budget): the error surfaces instead.
MAX_ATTEMPTS = 4
MAX_WAIT = 120.0
RATE_LIMIT_FALLBACK_WAIT = 60.0
# Methods safe to resend after a 5xx or a dropped connection: the request may
# have been applied.
IDEMPOTENT_METHODS = frozenset({"GET", "PATCH"})
# Transport failures (connection reset, DNS, timeout): no HTTP status at all.
# HTTPError subclasses URLError, so it must be handled before these.
TRANSPORT_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError)
# Issue fields a person's triage changes. updated_at has one-second resolution,
# so a change in the same second as the listing is caught by the others.
TRIAGE_FIELDS = ("updated_at", "state", "title", "body", "comments")
# The parts of an issue body that change on every sweep without the finding
# changing: the last-seen sha and the sha in the location permalink.
VOLATILE_RES = (
    re.compile(r"^(\*\*Last seen at:\*\* `)[^`\n]*`", re.MULTILINE),
    re.compile(r"^(\*\*Location:\*\* .*\]\([^)\n]*?/blob/)[^/)\s]+/", re.MULTILINE),
)


class Client(Protocol):
    repo: str

    def request(self, method: str, path: str, body: Any = None) -> Any: ...

    def paginate(self, path: str) -> list[Any]: ...


def _rate_limit_delay(code: int, headers: Any, now: float) -> float | None:
    """Wait demanded by a 403/429 response, or None if it is not a rate limit."""
    retry_after = (headers.get("Retry-After") or "").strip()
    if retry_after.isdigit():
        return float(retry_after)
    reset = (headers.get("x-ratelimit-reset") or "").strip()
    if headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
        return max(float(reset) - now, 0.0) + 1.0
    if code == 429:
        return RATE_LIMIT_FALLBACK_WAIT
    return None  # a plain 403 is a permission error, retrying cannot help


def retry_delay(
    err: urllib.error.HTTPError, method: str, attempt: int, now: float
) -> float | None:
    """Seconds to wait before resending a failed request, or None to give up.

    ``attempt`` is the 0-based index of the request that just failed.
    """
    if attempt + 1 >= MAX_ATTEMPTS:
        return None
    if err.code in (403, 429):
        delay = _rate_limit_delay(err.code, err.headers or {}, now)
    elif 500 <= err.code < 600 and method in IDEMPOTENT_METHODS:
        delay = float(2**attempt)
    else:
        delay = None
    if delay is None or delay > MAX_WAIT:
        return None
    return delay


class GitHub:
    """Minimal GitHub REST client for one repository."""

    def __init__(
        self,
        token: str,
        repo: str,
        api: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not api.startswith("https://"):
            raise ValueError(f"refusing non-https API URL: {api}")
        self.token = token
        self.repo = repo
        self.api = api.rstrip("/")
        self.sleep = sleep
        self.clock = clock

    def _build(self, method: str, path: str, data: bytes | None) -> Any:
        req = urllib.request.Request(  # noqa: S310 - https enforced in __init__
            f"{self.api}/repos/{self.repo}{path}", data=data, method=method
        )
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        return req

    def request(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode()
        attempt = 0
        while True:
            req = self._build(method, path, data)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310  # nosec B310
                    raw = resp.read()
            except urllib.error.HTTPError as err:
                delay = retry_delay(err, method, attempt, self.clock())
                if delay is None:
                    raise
                print(
                    f"::notice title=sast-sweep::GitHub API {err.code} on {method} "
                    f"{path}; retrying in {delay:.0f}s"
                )
                self.sleep(delay)
                attempt += 1
                continue
            except TRANSPORT_ERRORS as err:
                if method not in IDEMPOTENT_METHODS or attempt + 1 >= MAX_ATTEMPTS:
                    raise
                delay = float(2**attempt)
                print(
                    f"::notice title=sast-sweep::GitHub API unreachable on {method} "
                    f"{path} ({err}); retrying in {delay:.0f}s"
                )
                self.sleep(delay)
                attempt += 1
                continue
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


def resolve_label(raw: str | None) -> str:
    """The sweep label; an empty input means the default (workflow inputs are '')."""
    return raw or DEFAULT_LABEL


def normalize(text: str) -> str:
    """Collapse all whitespace runs so reindenting does not change a fingerprint."""
    return " ".join(text.split())


def fingerprint(check_id: str, path: str, source: str, occurrence: int = 0) -> str:
    """Stable id of a finding.

    ``occurrence`` is the 0-based index among findings that share rule, path and
    normalised source, so identical code at several places in one file is
    tracked separately. It is not hashed for the first occurrence, which keeps
    every fingerprint issued before this parameter existed valid.
    """
    digest = hashlib.sha256()
    parts = [check_id, path, normalize(source)]
    if occurrence:
        parts.append(str(occurrence))
    for part in parts:
        digest.update(part.encode())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def sanitize(text: str, limit: int) -> str:
    """Cap length and strip HTML comment delimiters so text cannot forge a marker."""
    text = text.replace("\r", "")
    # Repeat: removing one delimiter can splice the remainder into a new one.
    while "<!--" in text or "-->" in text:
        text = text.replace("<!--", "").replace("-->", "")
    if len(text) > limit:
        text = text[:limit] + "\n... (truncated)"
    return text


def fence(text: str) -> str:
    """Wrap text in a code fence longer than any backtick run it contains."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{text}\n{ticks}"


def marker(fp: str, rule: str) -> str:
    return f"<!-- sast-sweep: fp={fp} rule={RULE_SAFE_RE.sub('_', rule)[:300]} -->"


def parse_marker(body: str | None) -> str | None:
    match = MARKER_RE.search(body or "")
    return match.group(1) if match else None


def read_source(root: Path, path: str, start: int, end: int) -> str:
    """Matched lines read from the checkout, for findings Semgrep redacts."""
    try:
        target = (root / path).resolve()
        target.relative_to(root.resolve())
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, ValueError):
        return ""
    return "\n".join(lines[max(start - 1, 0) : max(end, start)])


def load_findings(report: dict[str, Any], root: Path) -> dict[str, dict[str, Any]]:
    """Findings keyed by fingerprint; identical matches get distinct occurrence ids.

    A report without a ``results`` list is incomplete and raises ValueError, so a
    truncated scan can never be mistaken for "everything was fixed".
    """
    results = report.get("results")
    if not isinstance(results, list):
        raise ValueError("report has no 'results' list")
    parsed = []
    for res in results:
        extra = res.get("extra") or {}
        path = str(res["path"])
        start = int((res.get("start") or {}).get("line") or 1)
        end = int((res.get("end") or {}).get("line") or start)
        source = str(extra.get("lines") or "")
        if source.strip() in NO_SOURCE:
            source = read_source(root, path, start, end)
        parsed.append((str(res["check_id"]), path, start, end, extra, source))
    # Location order makes the occurrence index deterministic across runs.
    parsed.sort(key=lambda item: (item[1], item[2], item[0]))
    findings: dict[str, dict[str, Any]] = {}
    seen: dict[tuple[str, str, str], int] = {}
    for check_id, path, start, _end, extra, source in parsed:
        key = (check_id, path, normalize(source))
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        fp = fingerprint(check_id, path, source, occurrence)
        findings[fp] = {
            "fp": fp,
            "rule": check_id,
            "path": path,
            "line": start,
            "severity": str(extra.get("severity") or "UNKNOWN"),
            "message": str(extra.get("message") or ""),
            "source": source,
        }
    return findings


def title_for(finding: dict[str, Any]) -> str:
    short = finding["rule"].rsplit(".", 1)[-1]
    text = sanitize(f"[sast] {short}: {finding['path']}", PATH_MAX)
    return text.replace("\n", " ")[:TITLE_MAX]


def body_for(finding: dict[str, Any], repo: str, sha: str, server: str) -> str:
    path = finding["path"]
    line = finding["line"]
    url = f"{server}/{repo}/blob/{sha}/{urllib.parse.quote(path)}#L{line}"
    snippet = (
        sanitize(finding["source"], SNIPPET_MAX).strip("\n") or "(source unavailable)"
    )
    shown_path = sanitize(path, PATH_MAX).replace("`", "'").replace("\n", " ")
    message = sanitize(finding["message"], MESSAGE_MAX)
    shown_rule = (
        sanitize(finding["rule"], PATH_MAX).replace("`", "'").replace("\n", " ")
    )
    return (
        f"**Rule:** `{shown_rule}`\n"
        f"**Severity:** {sanitize(finding['severity'], 40)}\n"
        f"**Location:** [`{shown_path}:{line}`]({url})\n"
        f"**Last seen at:** `{sha}`\n\n"
        f"{message}\n\n"
        f"{fence(snippet)}\n\n"
        "Close this issue to mark the finding as triaged or a false positive; it "
        "will not be reopened. It is closed automatically once the finding is "
        "no longer detected.\n\n"
        f"{marker(finding['fp'], finding['rule'])}\n"
    )


def stable_body(body: str) -> str:
    """The body with the per-sweep sha masked, for deciding whether to edit.

    Without this every open issue would be rewritten on every sweep (the sha
    changes with each commit), burning API quota for no content change.
    """
    for pattern in VOLATILE_RES:
        body = pattern.sub(lambda m: f"{m.group(1)}-", body, count=1)
    return body


def without_pending(body: str) -> str:
    return body.replace(f"{NOTICE_PENDING_MARKER}\n", "").replace(
        NOTICE_PENDING_MARKER, ""
    )


def ensure_label(gh: Client, name: str, dry_run: bool) -> None:
    quoted = urllib.parse.quote(name, safe="")
    try:
        gh.request("GET", f"/labels/{quoted}")
    except urllib.error.HTTPError as err:
        if err.code != 404:
            raise
        if dry_run:
            print(f"[dry-run] would create label {name}")
            return
        gh.request(
            "POST",
            "/labels",
            {"name": name, "color": LABEL_COLOR, "description": LABEL_DESCRIPTION},
        )


def existing_issues(gh: Client, label: str) -> dict[str, dict[str, Any]]:
    """Fingerprint -> issue for every marked issue with the label (open preferred)."""
    issues = gh.paginate(
        f"/issues?state=all&labels={urllib.parse.quote(label, safe='')}"
    )
    by_fp: dict[str, dict[str, Any]] = {}
    for issue in issues:
        if "pull_request" in issue:
            continue
        fp = parse_marker(issue.get("body"))
        if fp is None:
            continue
        known = by_fp.get(fp)
        if known is None or (
            known.get("state") != "open" and issue.get("state") == "open"
        ):
            by_fp[fp] = issue
    return by_fp


def _login(user: Any) -> str | None:
    return (user or {}).get("login")


def _names(items: Any, key: str) -> list[str]:
    """Sorted names of labels/assignees (objects in API replies, or plain names)."""
    if not isinstance(items, list):
        return [repr(items)] if items else []
    return sorted(str(i.get(key) if isinstance(i, dict) else i) for i in items)


def triage_snapshot(issue: dict[str, Any]) -> tuple[Any, ...]:
    """The issue fields a person's triage changes, for a changed-since check."""
    return (
        *(issue.get(key) for key in TRIAGE_FIELDS),
        _names(issue.get("labels"), "name"),
        _names(issue.get("assignees"), "login"),
    )


def last_transition(gh: Client, num: int) -> dict[str, Any] | None:
    """The issue's most recent closed/reopened event (events are oldest first)."""
    events = gh.paginate(f"/issues/{num}/events")
    moves = [e for e in events if e.get("event") in ("closed", "reopened")]
    return moves[-1] if moves else None


def by_sweep(event: dict[str, Any] | None, issue: dict[str, Any]) -> bool:
    """Whether the event was made by the sweep's identity.

    The sweep opens every marked issue, so the issue author is the sweep's
    identity. An unknown author or actor counts as a person (leave it alone).
    """
    who = _login(issue.get("user"))
    return event is not None and who is not None and _login(event.get("actor")) == who


def superseded(gh: Client, ref: str, sha: str) -> str | None:
    """The branch head when it has moved past the scanned ``sha``, else None.

    Only branch refs are checked; tags and other refs cannot be superseded by a
    newer sweep of the same ref.
    """
    if not ref.startswith("refs/heads/") or not sha or sha == "unknown":
        return None
    branch = urllib.parse.quote(ref.removeprefix("refs/heads/"), safe="/")
    data = gh.request("GET", f"/git/ref/heads/{branch}") or {}
    head = (data.get("object") or {}).get("sha")
    return head if head and head != sha else None


class Counts(dict):
    """Action tallies for the summary line."""

    def __init__(self) -> None:
        super().__init__(
            created=0,
            updated=0,
            closed=0,
            reopened=0,
            unchanged=0,
            overflow=0,
            triaged=0,
            skipped=0,
            notices=0,
        )


class _Sweep:
    """One sweep's state: the client, options, and the action tallies."""

    def __init__(
        self,
        gh: Client,
        *,
        max_new: int,
        dry_run: bool,
        sha: str,
        server: str,
        label: str,
    ) -> None:
        self.gh = gh
        self.max_new = max_new
        self.dry_run = dry_run
        self.sha = sha
        self.server = server
        self.label = label
        self.counts = Counts()
        self.tag = "[dry-run] would " if dry_run else ""

    def write(self, method: str, path: str, body: Any) -> None:
        if not self.dry_run:
            self.gh.request(method, path, body)

    def sync(
        self, fp: str, finding: dict[str, Any], issue: dict[str, Any] | None
    ) -> None:
        body = body_for(finding, self.gh.repo, self.sha, self.server)
        if issue is None:
            self.create(fp, finding, body)
        elif issue.get("state") != "open":
            self.reopen(fp, issue, body)
        elif stable_body(issue.get("body") or "") != stable_body(body):
            print(f"{self.tag}update #{issue['number']} ({fp})")
            self.write("PATCH", f"/issues/{issue['number']}", {"body": body})
            self.counts["updated"] += 1
        else:
            self.counts["unchanged"] += 1

    def create(self, fp: str, finding: dict[str, Any], body: str) -> None:
        if self.counts["created"] >= self.max_new:
            self.counts["overflow"] += 1
            return
        print(
            f"{self.tag}create issue for {finding['rule']} in {finding['path']} ({fp})"
        )
        self.write(
            "POST",
            "/issues",
            {"title": title_for(finding), "body": body, "labels": [self.label]},
        )
        self.counts["created"] += 1

    def reopen(self, fp: str, issue: dict[str, Any], body: str) -> None:
        # Reopen only what the sweep itself closed (for example the rule was out
        # of the scan scope, or the finding regressed). The marker alone is not
        # enough: a person may have reopened and re-closed the issue as triaged
        # since, which leaves the marker in place but makes the closure theirs.
        num = issue["number"]
        if AUTO_CLOSED_MARKER not in (issue.get("body") or "") or not by_sweep(
            last_transition(self.gh, num), issue
        ):
            self.counts["triaged"] += 1
            return
        print(f"{self.tag}reopen #{num}: detected again ({fp})")
        self.write("PATCH", f"/issues/{num}", {"state": "open", "body": body})
        self.counts["reopened"] += 1

    def close(self, fp: str, issue: dict[str, Any]) -> None:
        num = issue["number"]
        # Re-read the issue: a person may have closed it (for example as not
        # planned) since the listing, and that triage must be preserved.
        current = self.gh.request("GET", f"/issues/{num}") or {}
        if current.get("state") != "open":
            self.counts["triaged"] += 1
            return
        # Changed since the listing (edit, label, comment): a person is acting
        # on it right now, so leave it for the next sweep. The fields are
        # compared, not just updated_at, which has one-second resolution.
        # Reopened by a person after an earlier auto-close: they disagree, so
        # never re-close it.
        last = last_transition(self.gh, num)
        reopened_by_person = bool(
            last and last.get("event") == "reopened" and not by_sweep(last, issue)
        )
        if triage_snapshot(current) != triage_snapshot(issue) or reopened_by_person:
            print(f"skip closing #{num}: changed by a person ({fp})")
            self.counts["skipped"] += 1
            return
        print(f"{self.tag}close #{num}: no longer detected ({fp})")
        # Close first, then comment: if the close fails the issue stays open
        # and the next sweep retries without a duplicate comment. The auto-closed
        # marker lets a later sweep reopen the issue if the finding comes back;
        # the pending marker records that the notice is still owed.
        closed_body = f"{current.get('body') or ''}\n{AUTO_CLOSED_MARKER}\n"
        self.write(
            "PATCH",
            f"/issues/{num}",
            {
                "state": "closed",
                "state_reason": "completed",
                "body": f"{closed_body}{NOTICE_PENDING_MARKER}\n",
            },
        )
        self.counts["closed"] += 1
        self.notify(issue, check_existing=False)

    def notify(self, issue: dict[str, Any], *, check_existing: bool) -> None:
        """Post the closure notice once, then clear the pending marker.

        The marker is cleared from a fresh read of the body, so an edit made
        since the listing (or during the comment POST) is kept.
        """
        num = issue["number"]
        try:
            if not (check_existing and self.notice_posted(issue)):
                self.write(
                    "POST",
                    f"/issues/{num}/comments",
                    {"body": f"Not detected in sweep at {self.sha}\n\n{NOTICE_MARKER}"},
                )
            if self.dry_run:
                return
            latest = (self.gh.request("GET", f"/issues/{num}") or {}).get("body") or ""
            if NOTICE_PENDING_MARKER in latest:
                self.write("PATCH", f"/issues/{num}", {"body": without_pending(latest)})
        except TRANSPORT_ERRORS as err:
            print(
                f"::warning title=sast-sweep::closure notice for #{num} not posted "
                f"({err}); a later sweep retries it."
            )

    def notice_posted(self, issue: dict[str, Any]) -> bool:
        """Whether the sweep already posted this close's notice.

        Only the sweep's own marked comment counts, and only one made at or
        after the latest close: a notice from an earlier close/reopen cycle, or
        a person quoting the marker, does not satisfy the current close.
        """
        num = issue["number"]
        last = last_transition(self.gh, num)
        if not last or last.get("event") != "closed":
            return False
        since = str(last.get("created_at") or "")
        comments = self.gh.paginate(f"/issues/{num}/comments")
        return any(
            NOTICE_MARKER in (c.get("body") or "")
            and by_sweep({"actor": c.get("user")}, issue)
            and str(c.get("created_at") or "") >= since
            for c in comments
        )

    def retry_notices(self, findings: dict[str, Any], known: dict[str, Any]) -> None:
        for fp, issue in known.items():
            body = issue.get("body") or ""
            if (
                fp in findings
                or issue.get("state") == "open"
                or AUTO_CLOSED_MARKER not in body
                or NOTICE_PENDING_MARKER not in body
            ):
                continue
            print(f"{self.tag}post the missing closure notice on #{issue['number']}")
            self.notify(issue, check_existing=True)
            self.counts["notices"] += 1


def sweep(  # noqa: PLR0913
    gh: Client,
    findings: dict[str, dict[str, Any]],
    *,
    label: str,
    max_new: int,
    close_fixed: bool,
    dry_run: bool,
    sha: str,
    server: str = "https://github.com",
) -> dict[str, int]:
    run = _Sweep(
        gh, max_new=max_new, dry_run=dry_run, sha=sha, server=server, label=label
    )
    ensure_label(gh, label, dry_run)
    known = existing_issues(gh, label)

    for fp, finding in findings.items():
        run.sync(fp, finding, known.get(fp))

    if close_fixed:
        for fp, issue in known.items():
            if fp not in findings and issue.get("state") == "open":
                run.close(fp, issue)

    # Issues closed in this sweep were open in the listing, so they are skipped.
    run.retry_notices(findings, known)

    counts = run.counts
    if counts["overflow"]:
        print(
            f"::warning title=sast-sweep::{counts['overflow']} new finding(s) exceed "
            f"max-new-issues={max_new}; they are filed by a later sweep."
        )
    return dict(counts)


def summary_line(total: int, counts: dict[str, int], dry_run: bool) -> str:
    prefix = "(dry-run) " if dry_run else ""
    return (
        f"{prefix}SAST sweep: {total} finding(s); {counts['created']} created, "
        f"{counts['updated']} updated, {counts['closed']} closed as fixed, "
        f"{counts['reopened']} reopened, "
        f"{counts['triaged']} triaged (closed), "
        f"{counts['skipped']} left to a person, "
        f"{counts['overflow']} over the cap"
    )


def parse_max_new(raw: str | None) -> int:
    """The max-new-issues input as a non-negative whole number (empty means 20)."""
    text = (raw or "").strip() or "20"
    if not re.fullmatch(r"\d+", text):
        raise ValueError(
            f"max-new-issues must be a non-negative whole number, got {text!r}"
        )
    return int(text)


def _flag(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes"}


def _load_report() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    report = json.loads(Path(os.environ["SWEEP_JSON"]).read_text(encoding="utf-8"))
    findings = load_findings(report, Path(os.environ.get("GITHUB_WORKSPACE") or "."))
    return report, findings


def _report_line(line: str, *, notice: bool = False) -> None:
    print(f"::notice title=sast-sweep::{line}" if notice else line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def _close_fixed(report: dict[str, Any]) -> bool:
    if not _flag(os.environ.get("SWEEP_CLOSE_FIXED")):
        return False
    if report.get("errors"):
        # Semgrep exits 0 on non-fatal errors (parse failures, timeouts) and
        # skips the affected files, so their findings are absent from a partial
        # report: absence is not evidence of a fix.
        print(
            "::warning title=sast-sweep::Semgrep reported "
            f"{len(report['errors'])} non-fatal error(s); skipping auto-close "
            "of findings that were not detected."
        )
        return False
    return True


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    # `or` rather than a get() default: workflow inputs arrive as empty strings.
    label = resolve_label(os.environ.get("SWEEP_LABEL"))
    dry_run = _flag(os.environ.get("SWEEP_DRY_RUN"))
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    sha = os.environ.get("HEAD_SHA") or "unknown"
    try:
        max_new = parse_max_new(os.environ.get("SWEEP_MAX_NEW"))
    except ValueError as err:
        print(f"::error title=sast-sweep::{err}")
        return 1
    try:
        report, findings = _load_report()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        print(f"::error title=sast-sweep::cannot read Semgrep report: {err}")
        return 1
    gh = GitHub(
        os.environ["GITHUB_TOKEN"],
        repo,
        os.environ.get("GITHUB_API_URL") or "https://api.github.com",
    )
    close_fixed = _close_fixed(report)
    try:
        head = superseded(gh, os.environ.get("HEAD_REF") or "", sha)
        if head:
            _report_line(
                f"SAST sweep: scanned {sha} but the branch head is now {head}; "
                "skipping the issue sync so this older run cannot overwrite a "
                "newer sweep's results.",
                notice=True,
            )
            return 0
        counts = sweep(
            gh,
            findings,
            label=label,
            max_new=max_new,
            close_fixed=close_fixed,
            dry_run=dry_run,
            sha=sha,
            server=server,
        )
    except urllib.error.HTTPError as err:
        print(f"::error title=sast-sweep::GitHub API error {err.code} on {err.url}")
        return 1
    except TRANSPORT_ERRORS as err:
        print(f"::error title=sast-sweep::GitHub API unreachable: {err}")
        return 1
    _report_line(summary_line(len(findings), counts, dry_run))
    return 0


if __name__ == "__main__":
    sys.exit(main())
