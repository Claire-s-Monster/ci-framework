"""#566: the run-block size guard must run before actionlint in `lint-and-format`.

An oversize bash `run:` block deadlocks actionlint (rhysd/actionlint #712), so
the guard has to fail fast ahead of it, and the job needs a timeout as a bound.
"""

from __future__ import annotations

import re

import yaml

from framework.tests.utils.pixi_meta import CI_WORKFLOW

GUARD_MARKER = "test_run_block_size.py"
ACTIONLINT_MARKER = "actionlint"
GUARD_RE = re.compile(r"^\s*pixi run\b.*\bpytest\b.*\btest_run_block_size\.py\b")
ACTIONLINT_RE = re.compile(rf"^\s*pixi run -e dev {ACTIONLINT_MARKER}\s*$")


def _lint_job() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["lint-and-format"]


def _has_command(run: str, pattern: re.Pattern[str]) -> bool:
    """True if a non-comment line of the run block matches the command."""
    return any(
        pattern.match(line)
        for line in run.splitlines()
        if not line.lstrip().startswith("#")
    )


def _first_step_index(steps: list[dict], pattern: re.Pattern[str]) -> int | None:
    for index, step in enumerate(steps):
        if _has_command(step.get("run", ""), pattern):
            return index
    return None


def test_command_matcher_ignores_marker_text():
    # Self-test: a run block that only mentions the marker (comment or echo)
    # must not count as running the guard.
    marker_only = f"# runs {GUARD_MARKER} first\necho {GUARD_MARKER}\n"
    assert not _has_command(marker_only, GUARD_RE)
    real = f"pixi run -e quality pytest framework/tests/workflows/{GUARD_MARKER} -v"
    assert _has_command(real, GUARD_RE)
    assert not _has_command(f"# pixi run -e dev {ACTIONLINT_MARKER}", ACTIONLINT_RE)
    assert _has_command(f"pixi run -e dev {ACTIONLINT_MARKER}", ACTIONLINT_RE)


def test_size_guard_runs_before_actionlint():
    steps = _lint_job()["steps"]
    guard = _first_step_index(steps, GUARD_RE)
    lint = _first_step_index(steps, ACTIONLINT_RE)
    assert guard is not None, f"lint-and-format has no step running {GUARD_MARKER}"
    assert lint is not None, "lint-and-format has no actionlint step"
    assert guard < lint, (
        "the run-block size guard must precede actionlint so an oversize bash "
        "block fails fast instead of hanging it (#566)"
    )


def test_lint_job_has_timeout():
    timeout = _lint_job().get("timeout-minutes")
    assert isinstance(timeout, int) and timeout > 0, (
        "lint-and-format needs timeout-minutes to bound an actionlint hang"
    )
