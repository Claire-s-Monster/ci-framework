"""Guard against oversize bash `run:` blocks that hang actionlint.

actionlint 1.7.7 deadlocks before it starts shellcheck when a bash `run:`
script is larger than about 8 KB (the script is piped through a buffer,
rhysd/actionlint #712). Measured boundary: 8150 bytes lints fine, 8248 hangs.
Large scripts must use `shell: python3 {0}` or be shortened.

Only `.github/workflows/*.yml` is walked. actionlint lints just those files;
composite actions (`actions/*/action.yml`) are never passed to it, so their
large run blocks (up to 28 KB) cannot hang it and checking them would only add
false positives.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
MAX_RUN_BYTES = 8000
BASH_LIKE = {"bash", "sh"}


def _shell_name(shell: Any) -> str:
    """First word of a shell spec, without any directory (e.g. `bash -e {0}`)."""
    if not isinstance(shell, str) or not shell.strip():
        return "bash"
    return shell.split()[0].rsplit("/", 1)[-1]


def _effective_shell(step: dict, job: dict, doc: dict) -> str:
    for scope in (step, job.get("defaults", {}), doc.get("defaults", {})):
        shell = (
            scope.get("shell")
            if scope is step
            else (scope.get("run") or {}).get("shell")
        )
        if shell:
            return _shell_name(shell)
    return "bash"


def _iter_steps(doc: dict):
    """Yield (step, job) for workflow jobs and composite actions."""
    for job in (doc.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            yield step, job
    runs = doc.get("runs")
    if isinstance(runs, dict):
        for step in runs.get("steps") or []:
            yield step, {}


def oversize_steps(doc: dict) -> list[tuple[str, int]]:
    """Return (step label, byte size) for bash/sh run blocks over the limit."""
    found = []
    for step, job in _iter_steps(doc):
        run = step.get("run")
        if not isinstance(run, str):
            continue
        if _effective_shell(step, job, doc) not in BASH_LIKE:
            continue
        size = len(run.encode())
        if size > MAX_RUN_BYTES:
            found.append((str(step.get("name") or step.get("id") or "<unnamed>"), size))
    return found


def count_run_steps(doc: dict) -> int:
    return sum(1 for step, _ in _iter_steps(doc) if isinstance(step.get("run"), str))


def _files() -> list[Path]:
    return sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml"))


# --- classifier self-test ----------------------------------------------------

BIG = "echo x\n" * 1200  # 8400 bytes, over the limit
UNDER = "echo x\n" * 1100  # 7700 bytes, under the limit


def test_oversize_classifier_self_test():
    bash_doc = {"jobs": {"j": {"steps": [{"name": "big", "run": BIG}]}}}
    assert oversize_steps(bash_doc) == [("big", len(BIG.encode()))]

    py_doc = {
        "jobs": {"j": {"steps": [{"name": "big", "shell": "python3 {0}", "run": BIG}]}}
    }
    assert oversize_steps(py_doc) == []

    job_default = {
        "jobs": {
            "j": {
                "defaults": {"run": {"shell": "bash"}},
                "steps": [{"name": "big", "run": BIG}],
            }
        }
    }
    assert len(oversize_steps(job_default)) == 1

    wf_default = {
        "defaults": {"run": {"shell": "bash"}},
        "jobs": {"j": {"steps": [{"name": "big", "run": BIG}]}},
    }
    assert len(oversize_steps(wf_default)) == 1

    py_default = {
        "defaults": {"run": {"shell": "python3 {0}"}},
        "jobs": {"j": {"steps": [{"name": "big", "run": BIG}]}},
    }
    assert oversize_steps(py_default) == []

    composite = {"runs": {"steps": [{"name": "big", "shell": "bash", "run": BIG}]}}
    assert len(oversize_steps(composite)) == 1

    small = {"jobs": {"j": {"steps": [{"name": "s", "run": "echo hi"}]}}}
    assert oversize_steps(small) == []

    under = {"jobs": {"j": {"steps": [{"name": "u", "run": UNDER}]}}}
    assert oversize_steps(under) == []


# --- real tree ---------------------------------------------------------------


def test_walk_visits_run_steps():
    total = 0
    for path in _files():
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), f"{path} did not parse as a mapping"
        total += count_run_steps(doc)
    assert total > 0, "walk found no run steps; the guard would pass vacuously"


@pytest.mark.parametrize("path", _files(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_no_oversize_bash_run_block(path):
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    rel = str(path.relative_to(REPO_ROOT))
    failures = [
        f"{rel}: step {name!r} has a {size}-byte bash run block "
        f"(limit {MAX_RUN_BYTES}); actionlint 1.7.7 hangs on bash scripts "
        "over ~8 KB (rhysd/actionlint issue #712). Use `shell: python3 {0}` "
        "or a smaller script."
        for name, size in oversize_steps(doc)
    ]
    assert not failures, "\n".join(failures)
