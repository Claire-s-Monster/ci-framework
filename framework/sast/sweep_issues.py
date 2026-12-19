#!/usr/bin/env python3
"""Turn a whole-repo Semgrep JSON report into deduplicated GitHub issues.

One issue per finding, identified by a fingerprint of the rule id, the file path
and the whitespace-normalised matched source (never line numbers, so a finding
survives code moving within a file). The fingerprint is embedded in the issue
body as a hidden marker ``<!-- sast-sweep: fp=<hex> rule=<id> -->``.

Per sweep:

- a fingerprint with no labelled issue gets a new issue (capped by
  SWEEP_MAX_NEW; the overflow is reported and picked up by a later sweep);
- an OPEN issue is edited only when its body would change (last-seen sha/line);
- a CLOSED issue stays closed (closing means triaged or false positive), unless
  the sweep itself closed it as fixed (hidden auto-closed marker): that one is
  reopened if the finding is detected again;
- an OPEN issue whose fingerprint is absent is closed as completed when
  SWEEP_CLOSE_FIXED is true (after re-reading it, so a closure made by a person
  in the meantime is left alone);
- identical matches in one file get distinct occurrence ids, one issue each;
- issues without the marker are never touched.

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
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Protocol

MARKER_RE = re.compile(r"<!-- sast-sweep: fp=([0-9a-f]{16}) rule=([\w./-]{1,300}) -->")
RULE_SAFE_RE = re.compile(r"[^\w./-]")
AUTO_CLOSED_MARKER = "<!-- sast-sweep: auto-closed -->"
SNIPPET_MAX = 2000
MESSAGE_MAX = 1000
PATH_MAX = 300
TITLE_MAX = 256  # GitHub rejects issue titles longer than 256 characters
LABEL_COLOR = "d93f0b"
LABEL_DESCRIPTION = "Finding from the scheduled SAST sweep"
NO_SOURCE = ("", "requires login")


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
        )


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
    counts = Counts()
    tag = "[dry-run] would " if dry_run else ""

    def write(method: str, path: str, body: Any) -> None:
        if not dry_run:
            gh.request(method, path, body)

    ensure_label(gh, label, dry_run)
    known = existing_issues(gh, label)

    for fp, finding in findings.items():
        issue = known.get(fp)
        body = body_for(finding, gh.repo, sha, server)
        if issue is None:
            if counts["created"] >= max_new:
                counts["overflow"] += 1
                continue
            print(
                f"{tag}create issue for {finding['rule']} in {finding['path']} ({fp})"
            )
            write(
                "POST",
                "/issues",
                {"title": title_for(finding), "body": body, "labels": [label]},
            )
            counts["created"] += 1
        elif issue.get("state") != "open":
            if AUTO_CLOSED_MARKER in (issue.get("body") or ""):
                # Closed by an earlier sweep, not by a person (for example the
                # rule was out of the scan scope, or the finding regressed).
                print(f"{tag}reopen #{issue['number']}: detected again ({fp})")
                write(
                    "PATCH",
                    f"/issues/{issue['number']}",
                    {"state": "open", "body": body},
                )
                counts["reopened"] += 1
            else:
                counts["triaged"] += 1
        elif (issue.get("body") or "") != body:
            print(f"{tag}update #{issue['number']} ({fp})")
            write("PATCH", f"/issues/{issue['number']}", {"body": body})
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1

    if close_fixed:
        for fp, issue in known.items():
            if fp in findings or issue.get("state") != "open":
                continue
            num = issue["number"]
            # Re-read the issue: a person may have closed it (for example as not
            # planned) since the listing, and that triage must be preserved.
            current = gh.request("GET", f"/issues/{num}") or {}
            if current.get("state") != "open":
                counts["triaged"] += 1
                continue
            print(f"{tag}close #{num}: no longer detected ({fp})")
            # Close first, then comment: if the close fails the issue stays open
            # and the next sweep retries without a duplicate comment. The marker
            # lets a later sweep reopen the issue if the finding comes back.
            write(
                "PATCH",
                f"/issues/{num}",
                {
                    "state": "closed",
                    "state_reason": "completed",
                    "body": f"{current.get('body') or ''}\n{AUTO_CLOSED_MARKER}\n",
                },
            )
            write(
                "POST",
                f"/issues/{num}/comments",
                {"body": f"Not detected in sweep at {sha}"},
            )
            counts["closed"] += 1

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
        f"{counts['triaged']} triaged (closed), {counts['overflow']} over the cap"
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


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    # `or` rather than a get() default: workflow inputs arrive as empty strings.
    label = os.environ.get("SWEEP_LABEL") or "sast-sweep"
    dry_run = _flag(os.environ.get("SWEEP_DRY_RUN"))
    server = os.environ.get("GITHUB_SERVER_URL") or "https://github.com"
    try:
        max_new = parse_max_new(os.environ.get("SWEEP_MAX_NEW"))
    except ValueError as err:
        print(f"::error title=sast-sweep::{err}")
        return 1
    try:
        report = json.loads(Path(os.environ["SWEEP_JSON"]).read_text(encoding="utf-8"))
        findings = load_findings(
            report, Path(os.environ.get("GITHUB_WORKSPACE") or ".")
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        print(f"::error title=sast-sweep::cannot read Semgrep report: {err}")
        return 1
    gh = GitHub(
        os.environ["GITHUB_TOKEN"],
        repo,
        os.environ.get("GITHUB_API_URL") or "https://api.github.com",
    )
    close_fixed = _flag(os.environ.get("SWEEP_CLOSE_FIXED"))
    if close_fixed and report.get("errors"):
        # Semgrep exits 0 on non-fatal errors (parse failures, timeouts) and
        # skips the affected files, so their findings are absent from a partial
        # report: absence is not evidence of a fix.
        print(
            "::warning title=sast-sweep::Semgrep reported "
            f"{len(report['errors'])} non-fatal error(s); skipping auto-close "
            "of findings that were not detected."
        )
        close_fixed = False
    try:
        counts = sweep(
            gh,
            findings,
            label=label,
            max_new=max_new,
            close_fixed=close_fixed,
            dry_run=dry_run,
            sha=os.environ.get("HEAD_SHA") or "unknown",
            server=server,
        )
    except urllib.error.HTTPError as err:
        print(f"::error title=sast-sweep::GitHub API error {err.code} on {err.url}")
        return 1
    line = summary_line(len(findings), counts, dry_run)
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
