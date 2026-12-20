"""#566: the run-block size guard must run before actionlint in `lint-and-format`.

An oversize bash `run:` block deadlocks actionlint (rhysd/actionlint #712), so
the guard has to fail fast ahead of it, and the job needs a timeout as a bound.
"""

from __future__ import annotations

import yaml

from framework.tests.utils.pixi_meta import CI_WORKFLOW

GUARD_MARKER = "test_run_block_size.py"
ACTIONLINT_MARKER = "actionlint"


def _lint_job() -> dict:
    return yaml.safe_load(CI_WORKFLOW.read_text())["jobs"]["lint-and-format"]


def _first_step_index(steps: list[dict], marker: str) -> int | None:
    for index, step in enumerate(steps):
        if marker in step.get("run", ""):
            return index
    return None


def test_size_guard_runs_before_actionlint():
    steps = _lint_job()["steps"]
    guard = _first_step_index(steps, GUARD_MARKER)
    lint = _first_step_index(steps, f"pixi run -e dev {ACTIONLINT_MARKER}")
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
