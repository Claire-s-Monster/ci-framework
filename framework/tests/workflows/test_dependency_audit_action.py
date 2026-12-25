"""Wiring guard for the dependency-audit composite action (#567, phase 1).

`.github/actions/dependency-audit` runs scripts/dependency_audit.py, which stays
the single source of the audit logic. Until a release tag contains the action,
reusable-ci.yml and reusable-security.yml keep the inline copy guarded by
test_dependency_audit_workflows.py (a reusable workflow cannot use `./`, #262).

This module pins the contract the phase-2 switch relies on: the action runs the
real script, its env carries exactly the variables the script reads, its input
defaults equal the script's defaults, its outputs are exactly what the script
writes and what the callers read through `steps.audit.outputs.*`, and its env
keys match the inline steps it will replace.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

from framework.tests.utils.dependency_audit_harness import install_stubs

REPO_ROOT = Path(__file__).resolve().parents[3]
ACTION_DIR = REPO_ROOT / ".github" / "actions" / "dependency-audit"
ACTION = ACTION_DIR / "action.yml"
SCRIPT = REPO_ROOT / "scripts" / "dependency_audit.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CALLERS = (WORKFLOWS / "reusable-ci.yml", WORKFLOWS / "reusable-security.yml")
INLINE_STEP = "Run dependency audit"
RUN_LINE = 'python3 "$GITHUB_ACTION_PATH/../../../scripts/dependency_audit.py"'

# `_setting(environ, "KEY", "default")` in the script: every env var it reads.
_SETTING_RE = re.compile(r'_setting\(\s*environ,\s*"(\w+)",\s*"([^"]*)"\s*\)')
# `write_output(env, "key", ...)`: every output it writes, across line breaks.
_WRITE_OUTPUT_RE = re.compile(r'write_output\(\s*[\w.]+,\s*"([\w-]+)"')
_INPUT_EXPR_RE = re.compile(r"\$\{\{\s*inputs\.([\w-]+)\s*\}\}")
_AUDIT_OUTPUT_RE = re.compile(r"steps\.audit\.outputs\.([\w-]+)")


def _load(path: Path) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), f"{path} did not parse as a mapping"
    return doc


def _action() -> dict:
    return _load(ACTION)


def _action_step() -> dict:
    steps = _action()["runs"]["steps"]
    assert len(steps) == 1, "the action is a single step wrapping the script"
    return steps[0]


def _script_settings(text: str) -> dict[str, str]:
    return dict(_SETTING_RE.findall(text))


def _script_outputs(text: str) -> set[str]:
    return set(_WRITE_OUTPUT_RE.findall(text))


def _env_inputs(env: dict) -> dict[str, str]:
    """env var -> the input name it is wired from (`${{ inputs.<name> }}`)."""
    wired = {}
    for key, value in env.items():
        match = _INPUT_EXPR_RE.fullmatch(str(value).strip())
        assert match is not None, f"{key}={value!r} is not a bare inputs expression"
        wired[key] = match.group(1)
    return wired


def _caller_steps(path: Path) -> list[dict]:
    steps = _load(path)["jobs"]["python-dep-audit"]["steps"]
    assert steps, f"{path.name}: python-dep-audit has no steps"
    return steps


# --- extraction self-tests: the regexes below must not pass vacuously --------


def test_extractors_find_the_whole_script_contract():
    text = SCRIPT.read_text(encoding="utf-8")
    assert set(_script_settings(text)) == {
        "AUDIT_PROJECT_DIR",
        "AUDIT_SCAN_ENV",
        "AUDIT_SEVERITY_THRESHOLD",
        "AUDIT_TASK",
        "PIXI_ENV",
        "PIXI_VER",
    }
    assert _script_outputs(text) == {"status", "grype-json", "artifact-suffix"}


def test_extractors_self_test_on_a_synthetic_script():
    text = (
        'x = _setting(environ, "A_KEY", "dflt")\n'
        'write_output(cfg.environ,\n    "out-one", v)\n'
        'write_output(env, "out_two", v)\n'
    )
    assert _script_settings(text) == {"A_KEY": "dflt"}
    assert _script_outputs(text) == {"out-one", "out_two"}
    assert _script_settings("os.environ['A_KEY']") == {}


# --- the action itself ---------------------------------------------------------


def test_action_runs_the_real_script():
    step = _action_step()
    assert _action()["runs"]["using"] == "composite"
    assert step["id"] == "audit"
    assert step["shell"] == "bash"
    assert step["run"].strip() == RUN_LINE
    resolved = (ACTION_DIR / "../../../scripts/dependency_audit.py").resolve()
    assert resolved == SCRIPT.resolve()
    assert SCRIPT.is_file()


def test_action_inputs_reach_the_script_only_via_env():
    step = _action_step()
    assert "${{" not in step["run"]
    script = _script_settings(SCRIPT.read_text(encoding="utf-8"))
    wired = _env_inputs(step["env"])
    assert set(wired) == set(script), "env must carry exactly what the script reads"
    assert set(wired.values()) == set(_action()["inputs"]), "every input is wired"


def test_action_input_defaults_match_the_script_defaults():
    """An omitted input and an empty one must mean the same thing (#567)."""
    inputs = _action()["inputs"]
    script = _script_settings(SCRIPT.read_text(encoding="utf-8"))
    for env_key, input_name in _env_inputs(_action_step()["env"]).items():
        declared = inputs[input_name]
        assert declared["required"] is False, input_name
        assert str(declared["default"]) == script[env_key], input_name
        assert str(declared["description"]).strip(), input_name


def test_action_outputs_are_exactly_what_the_script_writes():
    outputs = _action()["outputs"]
    assert set(outputs) == _script_outputs(SCRIPT.read_text(encoding="utf-8"))
    for name, declared in outputs.items():
        assert declared["value"] == f"${{{{ steps.audit.outputs.{name} }}}}"
        assert str(declared["description"]).strip(), name


# --- the callers the action will replace in phase 2 ------------------------------


@pytest.mark.parametrize("path", CALLERS, ids=lambda p: p.name)
def test_inline_step_env_matches_the_action_env(path):
    inline = next(s for s in _caller_steps(path) if s.get("name") == INLINE_STEP)
    action_env = _action_step()["env"]
    assert set(inline["env"]) == set(action_env)
    declared = _load(path).get("on") or _load(path).get(True)
    caller_inputs = declared["workflow_call"]["inputs"]
    action_wired = _env_inputs(action_env)
    for key, value in inline["env"].items():
        if key == "AUDIT_PROJECT_DIR":
            continue  # caller-side: package-path or "." (see the action input)
        caller_input = _env_inputs({key: value})[key]
        assert caller_input == action_wired[key], key
        assert caller_input in caller_inputs, f"{path.name}: inputs.{caller_input}"


@pytest.mark.parametrize("path", CALLERS, ids=lambda p: p.name)
def test_callers_read_only_declared_action_outputs(path):
    text = yaml.safe_dump(_caller_steps(path))
    read = set(_AUDIT_OUTPUT_RE.findall(text))
    assert read, f"{path.name}: no steps.audit.outputs reference found"
    assert read <= set(_action()["outputs"]), read - set(_action()["outputs"])


@pytest.mark.parametrize("path", CALLERS, ids=lambda p: p.name)
def test_audit_jobs_set_a_job_level_timeout(path):
    """Composite steps cannot carry timeout-minutes, so the job must (#567)."""
    job = _load(path)["jobs"]["python-dep-audit"]
    assert job.get("timeout-minutes") == 30


# actions/runner action_yaml.json: the only keys a composite step accepts.
_RUN_STEP_KEYS = {
    "name",
    "id",
    "if",
    "run",
    "env",
    "continue-on-error",
    "working-directory",
    "shell",
}
_USES_STEP_KEYS = {"name", "id", "if", "uses", "continue-on-error", "with", "env"}


def _composite_action_files() -> list[Path]:
    found: list[Path] = []
    for root in (REPO_ROOT / "actions", REPO_ROOT / ".github" / "actions"):
        for pattern in ("action.yml", "action.yaml"):
            found.extend(root.rglob(pattern))
    return sorted(found)


def _step_key_violations(steps: list[dict]) -> list[str]:
    bad: list[str] = []
    for index, step in enumerate(steps):
        allowed = _USES_STEP_KEYS if "uses" in step else _RUN_STEP_KEYS
        bad.extend(f"step {index}: {key}" for key in step if key not in allowed)
    return bad


def _composite_violations(path: Path) -> list[str]:
    runs = _load(path).get("runs") or {}
    if runs.get("using") != "composite":
        return []
    return _step_key_violations(runs["steps"])


def test_step_key_check_flags_timeout_minutes():
    """Self-test: the guard below must fail on an unsupported step key."""
    assert _step_key_violations([{"run": "x", "shell": "bash"}]) == []
    assert _step_key_violations([{"uses": "a/b@c", "with": {}}]) == []
    assert _step_key_violations([{"run": "x", "timeout-minutes": 5}]) == [
        "step 0: timeout-minutes"
    ]
    assert _step_key_violations([{"uses": "a/b@c", "shell": "bash"}]) == [
        "step 0: shell"
    ]


def test_composite_action_steps_use_only_supported_keys():
    files = _composite_action_files()
    assert files, "no action.yml found under actions/ or .github/actions/"
    composites = [
        p for p in files if _load(p).get("runs", {}).get("using") == "composite"
    ]
    assert composites, "no composite action found - this guard would be vacuous"
    problems = {
        str(p.relative_to(REPO_ROOT)): v
        for p in composites
        if (v := _composite_violations(p))
    }
    assert problems == {}


def test_no_workflow_uses_the_action_before_a_release_contains_it():
    """Phase 1: a pinned `uses:` would dangle until a tag contains the action.

    Phase 2 (after the release) deletes this test together with the inline
    copies and pins both reusables to that tag.
    """
    users = [
        path.name
        for path in sorted(WORKFLOWS.glob("*.y*ml"))
        if "actions/dependency-audit" in path.read_text(encoding="utf-8")
    ]
    assert users == [], users


# --- behaviour: the action's run line drives the real script -----------------------


def _run_action(
    tmp_path: Path, inputs: dict[str, str], **stub_env: str
) -> tuple[int, str, dict[str, str], list[str]]:
    """Run the action step as the runner would: env built from inputs, bash -e.

    An input omitted from `inputs` takes its declared default, as GitHub does.
    The project fixture lives at `project-dir` (or the workspace root for ".")
    and the pixi/syft/grype stubs from the script harness are on PATH.
    """
    step = _action_step()
    declared = _action()["inputs"]
    values = {name: str(spec["default"]) for name, spec in declared.items()}
    values.update(inputs)
    work = tmp_path / "work"
    proj = work / (values["project-dir"] or ".")
    (proj / ".pixi" / "envs" / "default" / "conda-meta").mkdir(parents=True)
    (proj / "pyproject.toml").write_text("", encoding="utf-8")
    runner = tmp_path / "runner"
    runner.mkdir()
    bindir = tmp_path / "bin"
    install_stubs(bindir)
    output = tmp_path / "output"
    log = tmp_path / "calls.log"
    for path in (output, log):
        path.touch()
    env = {key: values[name] for key, name in _env_inputs(step["env"]).items()}
    proc = subprocess.run(  # noqa: S603
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],  # noqa: S607
        cwd=work,
        env={
            "PATH": f"{bindir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "RUNNER_TEMP": str(runner),
            "GITHUB_OUTPUT": str(output),
            "GITHUB_ACTION_PATH": str(ACTION_DIR),
            "FAKE_LOG": str(log),
            **stub_env,
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(
        line.split("=", 1) for line in output.read_text().splitlines() if "=" in line
    )
    calls = [
        call.replace(str(tmp_path), "<tmp>") for call in log.read_text().splitlines()
    ]
    return proc.returncode, proc.stdout + proc.stderr, outputs, calls


def test_action_runs_the_builtin_scan(tmp_path):
    rc, out, outputs, calls = _run_action(tmp_path, {"project-dir": "pkg"})
    assert rc == 0, out
    assert outputs["status"] == "ok"
    assert outputs["artifact-suffix"] == "-pkg"
    assert outputs["grype-json"].endswith("grype-results.json")
    assert calls[0] == (
        "pixi install --manifest-path <tmp>/work/pkg/pyproject.toml -e default"
    )


def test_action_empty_inputs_behave_like_defaults(tmp_path):
    """Composite inputs are exported even when empty; "" must mean the default."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    empty = dict.fromkeys(_action()["inputs"], "")
    rc_default, out_default, outputs_default, calls_default = _run_action(
        tmp_path / "a", {}
    )
    rc_empty, out_empty, outputs_empty, calls_empty = _run_action(tmp_path / "b", empty)
    assert rc_default == rc_empty == 0, out_default + out_empty
    assert outputs_empty["status"] == outputs_default["status"] == "ok"
    assert outputs_empty["artifact-suffix"] == outputs_default["artifact-suffix"] == ""
    assert calls_default, "the stubs logged nothing - this comparison is vacuous"
    assert calls_empty == calls_default


def test_action_findings_fail_the_step_and_set_status(tmp_path):
    """The callers' `steps.audit.outcome == 'failure'` gate needs a failing step."""
    rc, out, outputs, _calls = _run_action(
        tmp_path, {"project-dir": "pkg"}, FAKE_GRYPE_RC="2"
    )
    assert rc == 2, out
    assert outputs["status"] == "findings"
    assert outputs["grype-json"].endswith("grype-results.json")
