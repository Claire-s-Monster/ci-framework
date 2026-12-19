"""Behaviour tests for the SAST sweep issue sync, driven by an in-memory GitHub fake."""

from __future__ import annotations

import copy
import re
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from framework.sast import sweep_issues as si

REPO = "acme/widgets"
SHA = "a" * 40
SHA2 = "b" * 40
LABEL = "sast-sweep"


class FakeGitHub:
    def __init__(self) -> None:
        self.repo = REPO
        self.issues: dict[int, dict[str, Any]] = {}
        self.labels: set[str] = {LABEL}
        self.calls: list[tuple[str, str, Any]] = []

    @property
    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]

    def request(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path, body))
        if method == "GET" and path.startswith("/labels/"):
            if path.removeprefix("/labels/") not in self.labels:
                raise urllib.error.HTTPError("https://x", 404, "nf", {}, None)  # type: ignore[arg-type]
            return {}
        if method == "POST" and path == "/labels":
            self.labels.add(body["name"])
            return {}
        if method == "POST" and path == "/issues":
            num = len(self.issues) + 1
            self.issues[num] = {"number": num, "state": "open", **body}
            return self.issues[num]
        if method == "PATCH":
            self.issues[int(path.rsplit("/", 1)[1])].update(body)
            return {}
        if method == "GET" and re.fullmatch(r"/issues/\d+", path):
            return dict(self.issues[int(path.rsplit("/", 1)[1])])
        return {}

    def paginate(self, path: str) -> list[Any]:
        return list(self.issues.values())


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
    assert methods == ["PATCH", "POST"]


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
    assert comments[0][2] == {"body": f"Not detected in sweep at {SHA2}"}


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
