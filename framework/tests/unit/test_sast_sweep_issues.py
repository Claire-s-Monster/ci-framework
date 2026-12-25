"""Behaviour tests for the SAST sweep issue sync, driven by an in-memory GitHub fake."""

from __future__ import annotations

import copy
import re
import urllib.error
from collections.abc import Callable
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from framework.sast import sweep_issues as si

REPO = "acme/widgets"
SHA = "a" * 40
SHA2 = "b" * 40
LABEL = "sast-sweep"
BOT = "github-actions[bot]"
PERSON = "alice"


def http_error(code: int, headers: dict[str, str] | None = None) -> Exception:
    msg = Message()
    for key, value in (headers or {}).items():
        msg[key] = value
    return urllib.error.HTTPError("https://x", code, "err", msg, None)


class FakeGitHub:
    """In-memory GitHub: issues, their close/reopen events and comments.

    Writes made through ``request`` are attributed to the sweep (BOT); ``act``
    models a person changing an issue. Listings return copies, as the API does.
    """

    def __init__(self) -> None:
        self.repo = REPO
        self.issues: dict[int, dict[str, Any]] = {}
        self.events: dict[int, list[dict[str, Any]]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.labels: set[str] = {LABEL}
        self.calls: list[tuple[str, str, Any]] = []
        self.head: str | None = None
        self.fail_comments = False
        self.after_comment: Callable[[], None] | None = None
        self._clock = 0

    @property
    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]

    def _tick(self) -> str:
        # Zero-padded so timestamps order as strings, like GitHub's ISO 8601.
        self._clock += 1
        return f"t{self._clock:06d}"

    def act(self, num: int, actor: str = PERSON, **fields: Any) -> None:
        issue = self.issues[num]
        state = fields.get("state")
        stamp = self._tick()
        if state is not None and state != issue.get("state"):
            event = "closed" if state == "closed" else "reopened"
            self.events.setdefault(num, []).append(
                {"event": event, "actor": {"login": actor}, "created_at": stamp}
            )
        issue.update(fields)
        issue["updated_at"] = stamp

    def comment(self, num: int, body: str, actor: str = PERSON) -> None:
        self.comments.setdefault(num, []).append(
            {"body": body, "user": {"login": actor}, "created_at": self._tick()}
        )

    def request(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        comment = re.fullmatch(r"/issues/(\d+)/comments", path)
        if method == "GET" and path.startswith("/labels/"):
            if path.removeprefix("/labels/") not in self.labels:
                raise http_error(404)
            return {}
        if method == "GET" and path.startswith("/git/ref/heads/"):
            return {"object": {"sha": self.head}}
        if method == "POST" and path == "/labels":
            self.labels.add(body["name"])
            return {}
        if method == "POST" and path == "/issues":
            num = len(self.issues) + 1
            self.issues[num] = {
                "number": num,
                "state": "open",
                "user": {"login": BOT},
                "updated_at": "t0",
                **body,
            }
            return self.issues[num]
        if method == "POST" and comment:
            if self.fail_comments:
                raise http_error(502)
            self.comment(int(comment.group(1)), body["body"], BOT)
            if self.after_comment:
                self.after_comment()
            return {}
        if method == "PATCH":
            self.act(int(path.rsplit("/", 1)[1]), BOT, **body)
            return {}
        if method == "GET" and re.fullmatch(r"/issues/\d+", path):
            return copy.deepcopy(self.issues[int(path.rsplit("/", 1)[1])])
        return {}

    def paginate(self, path: str) -> list[Any]:
        sub = re.fullmatch(r"/issues/(\d+)/(events|comments)", path)
        if sub:
            store = self.events if sub.group(2) == "events" else self.comments
            return copy.deepcopy(store.get(int(sub.group(1)), []))
        return copy.deepcopy(list(self.issues.values()))


def report(*results: dict[str, Any]) -> dict[str, Any]:
    return {"results": list(results)}


def result(
    source: str = "eval(x)",
    path: str = "a.py",
    line: int = 3,
    rule: str = "r.rules.no-eval",
) -> dict[str, Any]:
    return {
        "check_id": rule,
        "path": path,
        "start": {"line": line},
        "end": {"line": line},
        "extra": {"message": "bad", "severity": "ERROR", "lines": source},
    }


def run(
    gh: FakeGitHub, *results: dict[str, Any], sha: str = SHA, **kw: Any
) -> dict[str, int]:
    opts: dict[str, Any] = {
        "label": LABEL,
        "max_new": 20,
        "close_fixed": True,
        "dry_run": False,
    }
    opts.update(kw)
    findings = si.load_findings(report(*results), Path("."))
    return si.sweep(gh, findings, sha=sha, **opts)


def test_creates_issue_with_marker_and_label() -> None:
    gh = FakeGitHub()
    assert run(gh, result())["created"] == 1
    issue = gh.issues[1]
    assert issue["title"] == "[sast] no-eval: a.py"
    assert issue["labels"] == [LABEL]
    assert si.parse_marker(issue["body"]) is not None
    assert f"/blob/{SHA}/a.py#L3" in issue["body"]


def test_second_run_creates_no_duplicate() -> None:
    gh = FakeGitHub()
    run(gh, result())
    counts = run(gh, result())
    assert len(gh.issues) == 1
    assert counts["created"] == 0
    assert counts["unchanged"] == 1


def test_identical_matches_in_one_file_get_one_issue_each() -> None:
    gh = FakeGitHub()
    run(gh, result(line=3), result(line=9))
    assert len(gh.issues) == 2
    # Order-independent and stable: a second sweep creates nothing new.
    counts = run(gh, result(line=9), result(line=3))
    assert counts["created"] == 0
    assert len(gh.issues) == 2


def test_first_occurrence_keeps_the_legacy_fingerprint() -> None:
    findings = si.load_findings(report(result(line=3), result(line=9)), Path("."))
    assert si.fingerprint("r.rules.no-eval", "a.py", "eval(x)") in findings


def test_report_without_results_list_is_rejected() -> None:
    with pytest.raises(ValueError, match="results"):
        si.load_findings({"errors": []}, Path("."))


def test_title_never_exceeds_github_limit() -> None:
    long_path = "d/" * 400 + "a.py"
    title = si.title_for({"rule": "r.x", "path": long_path})
    assert len(title) <= si.TITLE_MAX == 256


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, 20), ("", 20), ("0", 0), ("5", 5), (" 7 ", 7)]
)
def test_parse_max_new_accepts_whole_numbers(raw: str | None, expected: int) -> None:
    assert si.parse_max_new(raw) == expected


@pytest.mark.parametrize("raw", ["-1", "2.5", "abc", "1e3"])
def test_parse_max_new_rejects_bad_values(raw: str) -> None:
    with pytest.raises(ValueError, match="max-new-issues"):
        si.parse_max_new(raw)


def test_issue_closed_by_a_person_meanwhile_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = FakeGitHub()
    run(gh, result())
    stale = copy.deepcopy(si.existing_issues(gh, LABEL))
    gh.issues[1]["state"] = "closed"
    gh.issues[1]["state_reason"] = "not_planned"
    gh.calls.clear()
    monkeypatch.setattr(si, "existing_issues", lambda *_a, **_k: stale)
    counts = run(gh, sha=SHA2)
    assert counts["closed"] == 0
    assert gh.writes == []
    assert gh.issues[1]["state_reason"] == "not_planned"


def test_auto_closed_issue_is_reopened_when_finding_returns() -> None:
    gh = FakeGitHub()
    run(gh, result())
    run(gh, sha=SHA2)
    assert gh.issues[1]["state"] == "closed"
    assert si.AUTO_CLOSED_MARKER in gh.issues[1]["body"]
    assert si.parse_marker(gh.issues[1]["body"]) is not None
    counts = run(gh, result())
    assert counts["reopened"] == 1
    assert gh.issues[1]["state"] == "open"
    assert si.AUTO_CLOSED_MARKER not in gh.issues[1]["body"]


def test_close_is_issued_before_comment() -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.calls.clear()
    run(gh, sha=SHA2)
    methods = [c[0] for c in gh.writes]
    # Close (with the notice-pending marker), comment, then clear the marker.
    assert methods == ["PATCH", "POST", "PATCH"]
    assert gh.writes[0][2]["state"] == "closed"
    assert si.NOTICE_PENDING_MARKER in gh.writes[0][2]["body"]
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]
    assert si.AUTO_CLOSED_MARKER in gh.issues[1]["body"]


def test_update_open_issue_when_content_changes() -> None:
    gh = FakeGitHub()
    run(gh, result(line=3))
    counts = run(gh, result(line=40), sha=SHA2)
    assert counts["updated"] == 1
    assert f"{SHA2}/a.py#L40" in gh.issues[1]["body"]


def test_closed_issue_stays_closed() -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.issues[1]["state"] = "closed"
    gh.calls.clear()
    counts = run(gh, result())
    assert counts["triaged"] == 1
    assert gh.writes == []
    assert gh.issues[1]["state"] == "closed"


def test_close_fixed_comments_and_closes() -> None:
    gh = FakeGitHub()
    run(gh, result())
    counts = run(gh, sha=SHA2)
    assert counts["closed"] == 1
    assert gh.issues[1]["state"] == "closed"
    assert gh.issues[1]["state_reason"] == "completed"
    comments = [c for c in gh.calls if c[1] == "/issues/1/comments"]
    assert comments[0][2] == {
        "body": f"Not detected in sweep at {SHA2}\n\n{si.NOTICE_MARKER}"
    }


def test_close_fixed_disabled_leaves_issue_open() -> None:
    gh = FakeGitHub()
    run(gh, result())
    run(gh, close_fixed=False)
    assert gh.issues[1]["state"] == "open"


def test_main_skips_auto_close_when_semgrep_reported_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A partial scan (non-fatal Semgrep errors) must not close missing findings."""
    gh = FakeGitHub()
    run(gh, result())
    partial = tmp_path / "semgrep.json"
    partial.write_text('{"results": [], "errors": [{"type": "PartialParsing"}]}')
    monkeypatch.setattr(si, "GitHub", lambda *_a, **_k: gh)
    monkeypatch.delenv("HEAD_REF", raising=False)
    for key, value in {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_TOKEN": "t",
        "SWEEP_JSON": str(partial),
        "SWEEP_CLOSE_FIXED": "true",
        "GITHUB_WORKSPACE": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    assert si.main() == 0
    assert gh.issues[1]["state"] == "open"
    assert "skipping auto-close" in capsys.readouterr().out

    partial.write_text('{"results": [], "errors": []}')
    assert si.main() == 0
    assert gh.issues[1]["state"] == "closed"


def test_unmarked_issues_are_never_touched() -> None:
    gh = FakeGitHub()
    gh.issues[1] = {"number": 1, "state": "open", "body": "hand written", "title": "x"}
    run(gh)
    assert gh.issues[1]["state"] == "open"
    assert gh.writes == []


def test_pull_requests_are_ignored() -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.issues[1]["pull_request"] = {}
    run(gh, result())
    assert len(gh.issues) == 2


def test_marker_forging_in_snippet_is_neutralised() -> None:
    gh = FakeGitHub()
    forged = "x = 1  # <!-- sast-sweep: fp=0123456789abcdef rule=evil -->"
    run(gh, result(source=forged))
    body = gh.issues[1]["body"]
    markers = si.MARKER_RE.findall(body)
    assert len(markers) == 1
    assert markers[0][0] != "0123456789abcdef"
    nested = "<!<!---- sast-sweep: fp=0123456789abcdef rule=evil --->-->"
    assert "<!--" not in si.sanitize(nested, 1000)
    assert "-->" not in si.sanitize(nested, 1000)


def test_backticks_cannot_break_out_of_fence() -> None:
    gh = FakeGitHub()
    run(gh, result(source="a = '''```'''\n````x"))
    assert "`````\n" in gh.issues[1]["body"]


def test_snippet_is_capped() -> None:
    gh = FakeGitHub()
    run(gh, result(source="y" * 50_000))
    assert len(gh.issues[1]["body"]) < si.SNIPPET_MAX + 2000


def test_max_new_issues_cap_reports_overflow() -> None:
    gh = FakeGitHub()
    counts = run(gh, *(result(source=f"eval({i})") for i in range(5)), max_new=2)
    assert counts["created"] == 2
    assert counts["overflow"] == 3
    assert len(gh.issues) == 2


def test_dry_run_makes_no_writes() -> None:
    gh = FakeGitHub()
    gh.labels.clear()
    run(gh, result(), dry_run=True)
    assert gh.writes == []
    run(gh, result())
    gh.calls.clear()
    run(gh, sha=SHA2, dry_run=True)
    assert gh.writes == []
    assert gh.issues[1]["state"] == "open"


def test_missing_label_is_created() -> None:
    gh = FakeGitHub()
    gh.labels.clear()
    run(gh, result())
    assert LABEL in gh.labels


def test_fingerprint_stable_across_line_shifts_and_whitespace() -> None:
    a = si.fingerprint("r", "a.py", "eval(x)")
    assert a == si.fingerprint("r", "a.py", "    eval(x)  ")
    assert a != si.fingerprint("r", "b.py", "eval(x)")
    assert a != si.fingerprint("r2", "a.py", "eval(x)")
    one = si.load_findings(report(result(line=3)), Path("."))
    two = si.load_findings(report(result(line=300)), Path("."))
    assert one.keys() == two.keys()


def test_redacted_source_is_read_from_checkout(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\neval(y)\n")
    res = result(source="requires login", line=2)
    findings = si.load_findings(report(res), tmp_path)
    assert next(iter(findings.values()))["source"] == "eval(y)"
    res["path"] = "../../etc/passwd"
    assert next(iter(si.load_findings(report(res), tmp_path).values()))["source"] == ""


# --- #573 item 1: an older run must not sync over a newer one ----------------


def _main_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: FakeGitHub, results: str
) -> None:
    scan = tmp_path / "semgrep.json"
    scan.write_text(results)
    monkeypatch.setattr(si, "GitHub", lambda *_a, **_k: gh)
    for key, value in {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_TOKEN": "t",
        "SWEEP_JSON": str(scan),
        "SWEEP_CLOSE_FIXED": "true",
        "GITHUB_WORKSPACE": str(tmp_path),
        "HEAD_SHA": SHA,
        "HEAD_REF": "refs/heads/main",
    }.items():
        monkeypatch.setenv(key, value)


def test_main_skips_sync_when_scanned_sha_is_superseded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.calls.clear()
    gh.head = SHA2  # the branch moved on after this run's checkout
    _main_env(monkeypatch, tmp_path, gh, '{"results": [], "errors": []}')
    assert si.main() == 0
    assert gh.writes == []
    assert gh.issues[1]["state"] == "open"
    out = capsys.readouterr().out
    assert "::notice" in out
    assert "skipping the issue sync" in out
    assert ("GET", "/git/ref/heads/main", None) in gh.calls


def test_main_syncs_when_scanned_sha_is_the_branch_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.head = SHA
    _main_env(monkeypatch, tmp_path, gh, '{"results": [], "errors": []}')
    assert si.main() == 0
    assert gh.issues[1]["state"] == "closed"


def test_superseded_checks_only_branch_refs_with_a_known_sha() -> None:
    gh = FakeGitHub()
    gh.head = SHA2
    assert si.superseded(gh, "refs/heads/feat/x", SHA) == SHA2
    assert gh.calls[-1] == ("GET", "/git/ref/heads/feat/x", None)
    assert si.superseded(gh, "refs/heads/main", SHA2) is None
    gh.calls.clear()
    assert si.superseded(gh, "refs/tags/v1", SHA) is None
    assert si.superseded(gh, "", SHA) is None
    assert si.superseded(gh, "refs/heads/main", "unknown") is None
    assert gh.calls == []


# --- #573 item 2: a person's triage between sweeps wins ----------------------


def test_reclosed_by_a_person_after_auto_close_is_not_reopened() -> None:
    gh = FakeGitHub()
    run(gh, result())
    run(gh, sha=SHA2)  # auto-closed: body carries the auto-closed marker
    gh.act(1, state="open")
    gh.act(1, state="closed", state_reason="not_planned")
    assert si.AUTO_CLOSED_MARKER in gh.issues[1]["body"]
    gh.calls.clear()
    counts = run(gh, result())
    assert counts["reopened"] == 0
    assert counts["triaged"] == 1
    assert gh.writes == []
    assert gh.issues[1]["state"] == "closed"


def test_issue_reopened_by_the_sweep_can_be_closed_again() -> None:
    gh = FakeGitHub()
    run(gh, result())
    run(gh, sha=SHA2)
    assert run(gh, result())["reopened"] == 1
    assert run(gh, sha=SHA2)["closed"] == 1
    assert gh.issues[1]["state"] == "closed"


def test_person_reopening_an_auto_closed_issue_is_not_overridden() -> None:
    gh = FakeGitHub()
    run(gh, result())
    run(gh, sha=SHA2)
    gh.act(1, state="open")  # a person disagrees with the auto-close
    gh.calls.clear()
    counts = run(gh, sha=SHA2)
    assert counts["closed"] == 0
    assert counts["skipped"] == 1
    assert gh.writes == []
    assert gh.issues[1]["state"] == "open"


def test_issue_changed_by_a_person_since_the_listing_is_not_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = FakeGitHub()
    run(gh, result())
    stale = si.existing_issues(gh, LABEL)
    gh.act(1, body=gh.issues[1]["body"] + "\nlooking into it")  # still open
    gh.calls.clear()
    monkeypatch.setattr(si, "existing_issues", lambda *_a, **_k: stale)
    counts = run(gh, sha=SHA2)
    assert counts["closed"] == 0
    assert counts["skipped"] == 1
    assert gh.writes == []
    assert gh.issues[1]["body"].endswith("looking into it")


def test_by_sweep_treats_unknown_identity_as_a_person() -> None:
    event = {"event": "closed", "actor": {"login": BOT}}
    assert si.by_sweep(event, {"user": {"login": BOT}})
    assert not si.by_sweep(event, {"user": {"login": PERSON}})
    assert not si.by_sweep(event, {})
    assert not si.by_sweep({"event": "closed"}, {"user": {"login": BOT}})
    assert not si.by_sweep(None, {"user": {"login": BOT}})


# --- #573 item 3: no write for an unchanged finding; bounded retries ---------


def test_unchanged_finding_at_a_new_sha_makes_no_write() -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.calls.clear()
    counts = run(gh, result(), sha=SHA2)
    assert counts["unchanged"] == 1
    assert counts["updated"] == 0
    assert gh.writes == []


def test_stable_body_masks_only_the_per_sweep_sha() -> None:
    finding = next(iter(si.load_findings(report(result()), Path(".")).values()))
    one = si.body_for(finding, REPO, SHA, "https://github.com")
    two = si.body_for(finding, REPO, SHA2, "https://github.com")
    # Self-test: the masks match the real body, or the compare is vacuous.
    assert SHA not in si.stable_body(one)
    assert si.stable_body(one) == si.stable_body(two)
    moved = si.body_for({**finding, "line": 9}, REPO, SHA2, "https://github.com")
    assert si.stable_body(one) != si.stable_body(moved)
    reworded = si.body_for(
        {**finding, "message": "other"}, REPO, SHA, "https://github.com"
    )
    assert si.stable_body(one) != si.stable_body(reworded)


class _Resp:
    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self.raw


def _client(
    monkeypatch: pytest.MonkeyPatch, *script: Any, now: float = 1000.0
) -> tuple[si.GitHub, list[float]]:
    steps = list(script)
    slept: list[float] = []

    def urlopen(_req: Any, timeout: int) -> _Resp:
        step = steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return _Resp(step)

    monkeypatch.setattr(si.urllib.request, "urlopen", urlopen)
    gh = si.GitHub(
        "t", REPO, "https://api.example", sleep=slept.append, clock=lambda: now
    )
    return gh, slept


def test_request_honours_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    gh, slept = _client(monkeypatch, http_error(429, {"Retry-After": "5"}), b"{}")
    assert gh.request("PATCH", "/issues/1", {"body": "x"}) == {}
    assert slept == [5.0]


def test_request_waits_for_the_rate_limit_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limited = http_error(
        403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1010"}
    )
    gh, slept = _client(monkeypatch, limited, b"[]", now=1000.0)
    assert gh.request("POST", "/issues", {"title": "x"}) == []
    assert slept == [11.0]


def test_request_backs_off_on_5xx_for_idempotent_methods_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh, slept = _client(monkeypatch, *(http_error(502) for _ in range(si.MAX_ATTEMPTS)))
    with pytest.raises(urllib.error.HTTPError):
        gh.request("GET", "/issues/1")
    assert slept == [1.0, 2.0, 4.0]
    assert len(slept) == si.MAX_ATTEMPTS - 1
    # A POST may already have been applied: never resent on 5xx.
    gh, slept = _client(monkeypatch, http_error(502), b"{}")
    with pytest.raises(urllib.error.HTTPError):
        gh.request("POST", "/issues", {"title": "x"})
    assert slept == []


@pytest.mark.parametrize(
    "headers",
    [{}, {"x-ratelimit-remaining": "7"}, {"Retry-After": str(int(si.MAX_WAIT) + 1)}],
)
def test_request_does_not_retry_permission_errors_or_long_waits(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    gh, slept = _client(monkeypatch, http_error(403, headers), b"{}")
    with pytest.raises(urllib.error.HTTPError):
        gh.request("GET", "/issues/1")
    assert slept == []


# --- #573 item 4: a failed closure notice is posted by a later sweep ---------


def test_failed_closure_notice_is_retried_exactly_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.fail_comments = True
    counts = run(gh, sha=SHA2)
    assert counts["closed"] == 1
    assert gh.issues[1]["state"] == "closed"
    assert si.NOTICE_PENDING_MARKER in gh.issues[1]["body"]
    assert "closure notice for #1 not posted" in capsys.readouterr().out
    assert gh.comments.get(1, []) == []

    gh.fail_comments = False
    assert run(gh, sha=SHA2)["notices"] == 1
    assert [c["body"] for c in gh.comments[1]] == [
        f"Not detected in sweep at {SHA2}\n\n{si.NOTICE_MARKER}"
    ]
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]
    assert si.AUTO_CLOSED_MARKER in gh.issues[1]["body"]
    gh.calls.clear()
    assert run(gh, sha=SHA2)["notices"] == 0
    assert gh.writes == []


def test_notice_retry_does_not_duplicate_a_posted_comment() -> None:
    """Comment posted but the marker-clearing PATCH failed: only clear it."""
    gh = FakeGitHub()
    run(gh, result())
    run(gh, sha=SHA2)
    gh.issues[1]["body"] += f"{si.NOTICE_PENDING_MARKER}\n"
    assert run(gh, sha=SHA2)["notices"] == 1
    assert len(gh.comments[1]) == 1
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]


def test_auto_closed_issue_without_pending_marker_gets_no_notice() -> None:
    """Issues auto-closed before the pending marker existed are not re-notified."""
    gh = FakeGitHub()
    run(gh, result())
    gh.act(1, BOT, state="closed", body=gh.issues[1]["body"] + si.AUTO_CLOSED_MARKER)
    gh.calls.clear()
    assert run(gh, sha=SHA2)["notices"] == 0
    assert gh.writes == []


# --- PR #589 review follow-ups -----------------------------------------------


def test_notice_from_an_earlier_close_cycle_does_not_satisfy_a_new_one() -> None:
    gh = FakeGitHub()
    run(gh, result())
    run(gh, sha=SHA2)  # first close: notice posted
    assert run(gh, result())["reopened"] == 1
    gh.fail_comments = True
    run(gh, sha=SHA2)  # second close: notice fails, pending marker stays
    gh.fail_comments = False
    assert run(gh, sha=SHA2)["notices"] == 1
    assert len(gh.comments[1]) == 2
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]


def test_a_persons_comment_with_the_marker_does_not_suppress_the_notice() -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.fail_comments = True
    run(gh, sha=SHA2)
    gh.comment(1, f"quoting the bot: {si.NOTICE_MARKER}")  # not the sweep
    gh.fail_comments = False
    assert run(gh, sha=SHA2)["notices"] == 1
    authors = [c["user"]["login"] for c in gh.comments[1]]
    assert authors == [PERSON, BOT]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("body", "edited in the same second"),
        ("title", "renamed"),
        ("comments", 1),
        ("labels", [{"name": LABEL}, {"name": "triage"}]),
        ("assignees", [{"login": PERSON}]),
    ],
)
def test_same_second_change_since_the_listing_is_not_closed(
    monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    """updated_at has one-second resolution: a change can keep the same value."""
    gh = FakeGitHub()
    run(gh, result())
    stale = copy.deepcopy(si.existing_issues(gh, LABEL))
    gh.issues[1][field] = value  # updated_at deliberately left unchanged
    assert gh.issues[1]["updated_at"] == stale[next(iter(stale))]["updated_at"]
    gh.calls.clear()
    monkeypatch.setattr(si, "existing_issues", lambda *_a, **_k: stale)
    counts = run(gh, sha=SHA2)
    assert counts["closed"] == 0
    assert counts["skipped"] == 1
    assert gh.writes == []


def test_triage_snapshot_ignores_nothing_it_claims_to_compare() -> None:
    """Self-test for the guard above: identical copies match, each field counts."""
    issue = {
        "updated_at": "t1",
        "state": "open",
        "title": "x",
        "body": "b",
        "comments": 0,
        "labels": [{"name": LABEL}],
        "assignees": [],
    }
    assert si.triage_snapshot(issue) == si.triage_snapshot(copy.deepcopy(issue))
    for key in issue:
        changed = {**issue, key: "different"}
        assert si.triage_snapshot(changed) != si.triage_snapshot(issue), key


def test_retried_notice_keeps_a_persons_later_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.fail_comments = True
    run(gh, sha=SHA2)
    stale = copy.deepcopy(si.existing_issues(gh, LABEL))
    gh.act(1, body=gh.issues[1]["body"] + "note from alice\n")
    gh.fail_comments = False
    monkeypatch.setattr(si, "existing_issues", lambda *_a, **_k: stale)
    assert run(gh, sha=SHA2)["notices"] == 1
    assert "note from alice" in gh.issues[1]["body"]
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]


def test_clearing_the_pending_marker_keeps_an_edit_made_meanwhile() -> None:
    gh = FakeGitHub()
    run(gh, result())
    gh.after_comment = lambda: gh.act(1, body=gh.issues[1]["body"] + "edit\n")
    run(gh, sha=SHA2)
    assert gh.issues[1]["body"].endswith("edit\n")
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]
    assert si.AUTO_CLOSED_MARKER in gh.issues[1]["body"]


def test_reappearing_finding_drops_the_obsolete_closure_notice() -> None:
    """A pending 'Not detected' notice is moot once the finding is back."""
    gh = FakeGitHub()
    run(gh, result())
    gh.fail_comments = True
    run(gh, sha=SHA2)
    gh.fail_comments = False
    counts = run(gh, result())
    assert counts["reopened"] == 1
    assert counts["notices"] == 0
    assert gh.comments.get(1, []) == []
    assert si.NOTICE_PENDING_MARKER not in gh.issues[1]["body"]
    # Gone again: the new close posts its own notice.
    assert run(gh, sha=SHA2)["closed"] == 1
    assert len(gh.comments[1]) == 1


@pytest.mark.parametrize(
    "err", [urllib.error.URLError("connection reset"), TimeoutError("timed out")]
)
def test_request_retries_transport_errors_for_idempotent_methods_only(
    monkeypatch: pytest.MonkeyPatch, err: Exception
) -> None:
    gh, slept = _client(monkeypatch, err, b"{}")
    assert gh.request("GET", "/issues/1") == {}
    assert slept == [1.0]
    gh, slept = _client(monkeypatch, *(err for _ in range(si.MAX_ATTEMPTS)))
    with pytest.raises(type(err)):
        gh.request("PATCH", "/issues/1", {"body": "x"})
    assert slept == [1.0, 2.0, 4.0]
    gh, slept = _client(monkeypatch, err, b"{}")
    with pytest.raises(type(err)):
        gh.request("POST", "/issues", {"title": "x"})
    assert slept == []


def test_main_reports_a_transport_error_instead_of_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Down(FakeGitHub):
        def request(self, method: str, path: str, body: Any = None) -> Any:
            raise urllib.error.URLError("unreachable")

    _main_env(monkeypatch, tmp_path, Down(), '{"results": [], "errors": []}')
    assert si.main() == 1
    assert "::error title=sast-sweep::" in capsys.readouterr().out


def test_resolve_label_normalises_empty_input() -> None:
    assert si.resolve_label("") == si.resolve_label(None) == si.DEFAULT_LABEL
    assert si.resolve_label("custom") == "custom"
