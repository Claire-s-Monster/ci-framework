"""Structural guard for the Semgrep ruleset in rules/semgrep/.

The semantic check (`semgrep --test`) runs in the `semgrep-rules-test` job of
ci.yml. This module needs no semgrep binary: it keeps the ruleset well-formed,
keeps every rule covered by a positive and a negative fixture, and keeps the
CI job that executes the self-tests in place.
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
RULES_DIR = ROOT / "rules" / "semgrep"
FIXTURES_DIR = ROOT / "framework" / "tests" / "semgrep_fixtures"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
JOB = "semgrep-rules-test"

EXPECTED_IDS = {
    "ci-framework.gitpython-unsafe-options-enabled",
    "ci-framework.gitpython-unsafe-protocols-enabled",
    "ci-framework.git-ext-protocol-enabled",
    "ci-framework.subprocess-git-nonliteral-arg-without-separator",
    "ci-framework.gitpython-cmd-nonliteral-arg-without-separator",
}
SEVERITIES = {"ERROR", "WARNING", "INFO"}
ANNOTATION_RE = re.compile(r"#\s*(ruleid|ok):\s*([\w.\-]+)")


def _rules() -> list[dict]:
    rules: list[dict] = []
    for path in sorted(RULES_DIR.glob("*.yml")):
        rules.extend(yaml.safe_load(path.read_text())["rules"])
    return rules


def _annotations() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {"ruleid": set(), "ok": set()}
    for path in sorted(FIXTURES_DIR.glob("*.py")):
        for kind, rule_id in ANNOTATION_RE.findall(path.read_text()):
            found[kind].add(rule_id)
    return found


def test_expected_rules_present() -> None:
    ids = {rule["id"] for rule in _rules()}
    assert len(ids) >= 5, f"anti-vacuity: only {len(ids)} rules parsed"
    assert EXPECTED_IDS <= ids, f"missing rules: {sorted(EXPECTED_IDS - ids)}"


def test_rules_well_formed() -> None:
    for rule in _rules():
        rid = rule.get("id", "<no id>")
        assert rule.get("id"), "rule without id"
        assert rule.get("message"), f"{rid}: no message"
        assert rule.get("severity") in SEVERITIES, f"{rid}: bad severity"
        assert rule.get("languages"), f"{rid}: no languages"
        assert rule.get("metadata", {}).get("cwe"), f"{rid}: no metadata.cwe"


def test_every_rule_has_positive_and_negative_fixture() -> None:
    annotations = _annotations()
    for rule in _rules():
        rid = rule["id"]
        assert rid in annotations["ruleid"], f"{rid}: no `# ruleid:` fixture"
        assert rid in annotations["ok"], f"{rid}: no `# ok:` fixture"


def test_fixture_annotations_reference_known_rules() -> None:
    known = {rule["id"] for rule in _rules()}
    annotations = _annotations()
    unknown = (annotations["ruleid"] | annotations["ok"]) - known
    assert not unknown, f"fixtures reference unknown rules: {sorted(unknown)}"


def test_rules_dir_is_yaml_only() -> None:
    # rules/ is sparse-checked-out into adopter repos and scanned there.
    files = [p for p in RULES_DIR.rglob("*") if p.is_file()]
    assert files, "anti-vacuity: no files under rules/semgrep/"
    offenders = [str(p.relative_to(ROOT)) for p in files if p.suffix != ".yml"]
    assert not offenders, f"non-YAML files under rules/semgrep/: {offenders}"
    stray = [str(p.relative_to(ROOT)) for p in (ROOT / "rules").rglob("*.py")]
    assert not stray, f"Python files under rules/: {stray}"


def test_ci_runs_semgrep_self_tests() -> None:
    jobs = yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]
    assert JOB in jobs, f"ci.yml has no `{JOB}` job"
    runs = "\n".join(s.get("run", "") for s in jobs[JOB]["steps"])
    assert "semgrep --test" in runs
    assert "rules/semgrep/" in runs
    assert "framework/tests/semgrep_fixtures/" in runs
