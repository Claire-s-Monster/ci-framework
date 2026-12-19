"""Both reusable workflows expose shipped/custom Semgrep rule inputs."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

WORKFLOWS = [
    Path(".github/workflows/reusable-ci.yml"),
    Path(".github/workflows/reusable-security.yml"),
]


@pytest.fixture(scope="module", params=WORKFLOWS, ids=lambda p: p.name)
def doc(request: pytest.FixtureRequest) -> dict:
    return yaml.safe_load(request.param.read_text())


@pytest.fixture(scope="module")
def inputs(doc: dict) -> dict:
    # YAML 1.1 parses the bare `on:` key as boolean True.
    trigger = doc.get(True) or doc["on"]
    return trigger["workflow_call"]["inputs"]


@pytest.fixture(scope="module")
def steps(doc: dict) -> list[dict]:
    job = doc["jobs"].get("sast-semgrep")
    assert job is not None, "sast-semgrep job not found"
    assert job["steps"], "sast-semgrep has no steps"
    return job["steps"]


def _index(steps: list[dict], name: str) -> int:
    matches = [i for i, s in enumerate(steps) if s.get("name") == name]
    assert len(matches) == 1, f"expected exactly one step named {name!r}"
    return matches[0]


@pytest.mark.parametrize(
    ("name", "type_", "default"),
    [
        ("semgrep-ci-framework-rules", "boolean", False),
        ("semgrep-configs", "string", ""),
    ],
)
def test_input_shape(inputs, name, type_, default):
    spec = inputs[name]
    assert spec["type"] == type_
    assert spec["default"] == default
    assert spec["required"] is False
    assert spec["description"].strip()


def test_descriptions_are_consistent_across_inputs(inputs):
    assert "rules/semgrep" in inputs["semgrep-ci-framework-rules"]["description"]
    assert "space-separated" in inputs["semgrep-configs"]["description"]


def test_fetch_step_shape(steps):
    fetch = steps[_index(steps, "Fetch ci-framework Semgrep rules")]
    assert fetch["if"] == "inputs.semgrep-ci-framework-rules"
    assert fetch["uses"].startswith("actions/checkout@")
    with_ = fetch["with"]
    assert with_["repository"] == "${{ job.workflow_repository }}"
    assert with_["ref"] == "${{ job.workflow_sha }}"
    assert with_["path"] == ".ci-framework-semgrep"
    assert "rules/semgrep" in str(with_["sparse-checkout"]).split()
    assert with_["persist-credentials"] is False


def test_fetch_precedes_semgrep_run(steps):
    assert _index(steps, "Fetch ci-framework Semgrep rules") < _index(
        steps, "Run Semgrep"
    )


def test_verify_step_follows_fetch_and_is_gated_like_it(steps):
    fetch_i = _index(steps, "Fetch ci-framework Semgrep rules")
    verify_i = _index(steps, "Verify ci-framework Semgrep rules fetch")
    assert verify_i == fetch_i + 1
    verify = steps[verify_i]
    assert verify["if"] == steps[fetch_i]["if"]
    assert ".ci-framework-semgrep/rules/semgrep" in verify["run"]
    assert "exit 1" in verify["run"]
    assert "${{" not in verify["run"]


def test_semgrep_rules_env_composes_both_inputs(steps):
    env = steps[_index(steps, "Run Semgrep")]["env"]["SEMGREP_RULES"]
    assert "p/python" in env
    assert "p/security-audit" in env
    assert "inputs.semgrep-ci-framework-rules" in env
    assert "inputs.semgrep-configs" in env
    assert ".ci-framework-semgrep/rules/semgrep" in env


def test_no_run_script_interpolates_semgrep_inputs(steps):
    runs = [s["run"] for s in steps if "run" in s]
    assert runs
    for run in runs:
        assert "inputs.semgrep-" not in run


def test_fail_on_sast_gate_preserved(steps):
    gate = steps[_index(steps, "Fail on SAST findings")]
    assert gate["if"] == "inputs.fail-on-sast && steps.semgrep.outcome == 'failure'"
    assert steps[_index(steps, "Run Semgrep")]["continue-on-error"] is True
