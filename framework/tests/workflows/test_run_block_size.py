"""Guard against oversize bash `run:` blocks that hang actionlint.

actionlint 1.7.7 deadlocks before it starts shellcheck when a bash `run:`
script is larger than about 8 KB (the script is piped through a buffer,
rhysd/actionlint #712). Measured boundary: 8150 bytes lints fine, 8248 hangs.
Large scripts must use `shell: python3 {0}` or be shortened.

Every `.yml`/`.yaml` under `.github/workflows` (recursive) is walked, as
actionlint does. actionlint lints just those files;
composite actions (`actions/*/action.yml`) are never passed to it, so their
large run blocks (up to 28 KB) cannot hang it and checking them would only add
false positives.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
MAX_RUN_BYTES = 8000
BASH_LIKE = {"bash", "sh"}


def _is_shellchecked(shell: str) -> bool:
    """Mirror actionlint 1.7.7 rule_shellcheck.go runShellcheck: exactly `bash`
    or `sh`, or a spec starting with `bash ` / `sh `. `/bin/bash -e {0}` and
    `pwsh` are skipped by actionlint, so they cannot hang it."""
    return shell in BASH_LIKE or shell.startswith(("bash ", "sh "))


def _runs_on_windows(job: dict) -> bool:
    runs_on = job.get("runs-on")
    if isinstance(runs_on, dict):
        runs_on = runs_on.get("labels")
    labels = [runs_on] if isinstance(runs_on, str) else runs_on
    for label in labels if isinstance(labels, list) else []:
        low = str(label).lower()
        if low == "windows" or low.startswith("windows-"):
            return True
    return False


def _effective_shell(step: dict, job: dict, doc: dict) -> str:
    """Precedence as in actionlint getShellName: step, job default, workflow
    default, then pwsh on a Windows runner, else bash."""
    if step.get("shell"):
        return str(step["shell"])
    for scope in (job.get("defaults", {}), doc.get("defaults", {})):
        shell = (scope.get("run") or {}).get("shell")
        if shell:
            return str(shell)
    return "pwsh" if _runs_on_windows(job) else "bash"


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
        if not _is_shellchecked(_effective_shell(step, job, doc)):
            continue
        size = len(run.encode())
        if size > MAX_RUN_BYTES:
            found.append((str(step.get("name") or step.get("id") or "<unnamed>"), size))
    return found


def count_run_steps(doc: dict) -> int:
    return sum(1 for step, _ in _iter_steps(doc) if isinstance(step.get("run"), str))


def _files(root: Path | None = None) -> list[Path]:
    """actionlint lints .yml and .yaml files recursively under the workflows dir.

    Mirrors actionlint v1.7.7 linter.go L267-280: regular files only, matched
    with Go filepath.Ext, so bare `.yml`/`.yaml` names count (Python's
    Path.suffix is empty for them) and a directory named `x.yml` is skipped.
    """
    root = root or REPO_ROOT / ".github" / "workflows"
    # Go filepath.Walk uses Lstat: a symlink (dangling or to a directory) is a
    # non-directory entry, so actionlint collects it by suffix and then fails
    # reading it. Keep symlinks; skip only real directories.
    return sorted(
        p
        for p in root.rglob("*")
        if p.name.endswith((".yml", ".yaml")) and (p.is_symlink() or p.is_file())
    )


class _StrKeyLoader(yaml.SafeLoader):
    """SafeLoader whose scalar mapping keys are the literal source text.

    actionlint (yaml.v3 node.Value) sees job ids as raw text, so `on`/`yes`/
    `true`, and even `!!bool true`, are distinct keys. PyYAML would construct
    them as Python bools and merge the jobs. Duplicate keys raise instead of
    silently overwriting."""

    def construct_mapping(self, node, deep=False):
        if isinstance(node, yaml.MappingNode):
            self.flatten_mapping(node)
        mapping = {}
        for key_node, value_node in node.value:
            if isinstance(key_node, yaml.ScalarNode):
                key = key_node.value
            else:
                key = self.construct_object(key_node, deep=True)
            try:
                hash(key)
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found unhashable key",
                    key_node.start_mark,
                ) from exc
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def load_workflow(path: Path):
    return yaml.load(path.read_text(encoding="utf-8"), Loader=_StrKeyLoader)  # noqa: S506


def test_load_workflow_keeps_bool_like_job_ids(tmp_path):
    big = "echo x\n" * 1200
    body = "".join(f"          {line}\n" for line in big.splitlines())
    f = tmp_path / "w.yml"
    f.write_text(
        "jobs:\n"
        "  true:\n    steps:\n      - run: echo hi\n"
        "  on:\n    steps:\n      - run: |\n" + body
    )
    assert len(yaml.safe_load(f.read_text())["jobs"]) == 1  # old behaviour merges
    doc = load_workflow(f)
    assert set(doc["jobs"]) == {"true", "on"}
    assert len(oversize_steps(doc)) == 1


def test_load_workflow_keeps_tagged_bool_job_ids(tmp_path):
    body = "".join(f"          {line}\n" for line in ("echo x\n" * 1200).splitlines())
    f = tmp_path / "w.yml"
    f.write_text(
        "jobs:\n"
        "  !!bool true:\n    steps:\n      - run: echo hi\n"
        "  !!bool yes:\n    steps:\n      - run: |\n" + body
    )
    assert len(yaml.safe_load(f.read_text())["jobs"]) == 1  # PyYAML merges them
    doc = load_workflow(f)
    assert set(doc["jobs"]) == {"true", "yes"}
    assert len(oversize_steps(doc)) == 1


def test_load_workflow_rejects_duplicate_keys(tmp_path):
    f = tmp_path / "w.yml"
    f.write_text("jobs:\n  a:\n    steps: []\n  a:\n    steps: []\n")
    with pytest.raises(yaml.YAMLError, match="duplicate key"):
        load_workflow(f)


def test_files_keeps_symlinks(tmp_path):
    (tmp_path / "dangling.yml").symlink_to(tmp_path / "missing")
    (tmp_path / "d").mkdir()
    (tmp_path / "dirlink.yaml").symlink_to(tmp_path / "d", target_is_directory=True)
    found = {p.name for p in _files(tmp_path)}
    assert found == {"dangling.yml", "dirlink.yaml"}


def test_files_discovery_self_test(tmp_path):
    (tmp_path / "x.yml").mkdir()
    (tmp_path / "x.yml" / "nested.yaml").write_text("a: 1\n")
    (tmp_path / ".yml").write_text("a: 1\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.yaml").write_text("a: 1\n")
    (tmp_path / "c.txt").write_text("a: 1\n")
    found = {str(p.relative_to(tmp_path)) for p in _files(tmp_path)}
    assert found == {".yml", "sub/b.yaml", "x.yml/nested.yaml"}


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

    # actionlint-parity cases: bash with flags is checked, others are skipped
    for shell, expected in (
        ("bash -e {0}", 1),
        ("sh -e {0}", 1),
        ("/bin/bash -e {0}", 0),
        ("pwsh", 0),
    ):
        doc = {"jobs": {"j": {"steps": [{"name": "b", "shell": shell, "run": BIG}]}}}
        assert len(oversize_steps(doc)) == expected, shell

    for runs_on, expected in (
        ("windows-latest", 0),
        (["self-hosted", "Windows"], 0),
        ("ubuntu-latest", 1),
    ):
        doc = {
            "jobs": {"j": {"runs-on": runs_on, "steps": [{"name": "b", "run": BIG}]}}
        }
        assert len(oversize_steps(doc)) == expected, runs_on

    win_bash = {
        "jobs": {
            "j": {
                "runs-on": "windows-latest",
                "steps": [{"name": "b", "shell": "bash", "run": BIG}],
            }
        }
    }
    assert len(oversize_steps(win_bash)) == 1

    small = {"jobs": {"j": {"steps": [{"name": "s", "run": "echo hi"}]}}}
    assert oversize_steps(small) == []

    under = {"jobs": {"j": {"steps": [{"name": "u", "run": UNDER}]}}}
    assert oversize_steps(under) == []


# --- real tree ---------------------------------------------------------------


def test_walk_visits_run_steps():
    total = 0
    for path in _files():
        doc = load_workflow(path)
        assert isinstance(doc, dict), f"{path} did not parse as a mapping"
        total += count_run_steps(doc)
    assert total > 0, "walk found no run steps; the guard would pass vacuously"


@pytest.mark.parametrize("path", _files(), ids=lambda p: str(p.relative_to(REPO_ROOT)))
def test_no_oversize_bash_run_block(path):
    rel = str(path.relative_to(REPO_ROOT))
    try:
        doc = load_workflow(path)
    except OSError as exc:
        pytest.fail(f"{rel}: unreadable ({exc}); actionlint reports a read error")
    failures = [
        f"{rel}: step {name!r} has a {size}-byte bash run block "
        f"(limit {MAX_RUN_BYTES}); actionlint 1.7.7 hangs on bash scripts "
        "over ~8 KB (rhysd/actionlint issue #712). Use `shell: python3 {0}` "
        "or a smaller script."
        for name, size in oversize_steps(doc)
    ]
    assert not failures, "\n".join(failures)
