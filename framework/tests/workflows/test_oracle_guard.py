"""Guards for reusable-oracle-guard.yml and its caller template (#521).

The workflow is a security gate, so two kinds of test are needed:

* Structural: the shapes that keep the gate sound. It always runs (no
  `on.paths`, no job-level `if:`), checks out only the trusted base with
  persist-credentials: false, never executes PR-head code, and every
  `if ! ...` API/git failure branch ends in `exit 1`.
* Behavioural: the workflow's own `run:` scripts are extracted and EXECUTED
  against temporary git repositories, with a stub `gh` that serves fixture JSON.
  A green structural test proves the text looks right. These prove the scripts
  fail closed.

Each classifier has a self-test, and each harness has a mutation test showing
it can observe an injected `exit 0`, so no test can pass vacuously.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import cast

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "reusable-oracle-guard.yml"
TEMPLATE = (
    REPO_ROOT
    / "templates"
    / "github"
    / "workflows"
    / "oracle-guard-caller-template.yml"
)
DOC = REPO_ROOT / "docs" / "oracle-guard.md"
DOCS_INDEX = REPO_ROOT / "docs" / "README.md"
RELEASE_CONFIG = REPO_ROOT / ".release-please-config.json"

ORACLE = "tests/acceptance/oracle/"
MANIFEST = "tests/acceptance/oracle/MANIFEST.sha256"
SLUG = "oracle-app"
APP_ID = 4242
GUARD_SLUG = "oracle-guard-rules"
GUARD_APP_ID = 5151
GITHUB_ACTIONS_APP_ID = 15368
CHECK_NAMES = "oracle-audit, cross-model-review"
BYPASS_DOCS_URL = "https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset"
RULES_SECRETS = {
    "ORACLE_GUARD_RULES_APP_CLIENT_ID",
    "ORACLE_GUARD_RULES_APP_PRIVATE_KEY",
}

FETCH_STEP = "Fetch the head and merge candidate (objects only, never checked out)"
SCOPE_STEP = "Resolve oracle changes in the head and the merge candidate"
DECISION_STEP = "Require an explicit scope result"
MANIFEST_STEP = "Verify manifest hashes"
APPROVAL_STEP = "Require approver App check-runs"
RULES_STEP = "Verify branch rules (fail closed)"
MODE_STEP = "Select token mode"
MINT_STEP = "Mint GitHub App token"
EXPR_RE = re.compile(r"\$\{\{")


# --- loading -----------------------------------------------------------------


def load(path: Path = WORKFLOW) -> dict:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(doc, dict), f"{path} did not parse as a mapping"
    return doc


def on_block(doc: dict) -> dict:
    # PyYAML parses the bare key `on` as boolean True.
    block = doc.get("on", doc.get(True))
    assert isinstance(block, dict), "no `on:` mapping found"
    return block


def job() -> dict:
    jobs = load()["jobs"]
    assert len(jobs) == 1, "the gate must be a single job (no needs: chain)"
    return next(iter(jobs.values()))


def steps() -> list[dict]:
    return job()["steps"]


def step(name: str) -> dict:
    found = [s for s in steps() if s.get("name") == name]
    assert len(found) == 1, f"expected exactly one {name!r} step"
    return found[0]


def run_blocks() -> list[str]:
    return [s["run"] for s in steps() if "run" in s]


def if_matches(condition: object, expected: str) -> bool:
    return " ".join(str(condition).split()) == " ".join(expected.split())


# --- structural: triggers and the skipped-check trap -------------------------

FILTER_KEYS = {"paths", "paths-ignore", "branches", "branches-ignore", "types"}


def trigger_filters(on: dict) -> list[str]:
    """Event filters that could stop the workflow triggering on some PRs."""
    found = []
    for event, config in on.items():
        if event == "workflow_call":
            continue
        if isinstance(config, dict):
            found += [f"{event}.{k}" for k in config if k in FILTER_KEYS]
    return found


def test_trigger_filter_classifier_self_test():
    assert trigger_filters({"pull_request": {"paths": ["x"]}}) == ["pull_request.paths"]
    assert trigger_filters({"merge_group": {"branches": ["main"]}})
    assert trigger_filters({"pull_request": None, "merge_group": None}) == []
    assert trigger_filters({"workflow_call": {"inputs": {}}}) == []


def test_triggers_are_workflow_call_pull_request_and_merge_group():
    on = on_block(load())
    assert set(on) == {"workflow_call", "pull_request", "merge_group"}
    assert trigger_filters(on) == []


def test_inputs_names_types_and_defaults():
    inputs = on_block(load())["workflow_call"]["inputs"]
    assert set(inputs) == {
        "oracle-path",
        "manifest-path",
        "required-check-names",
        "approver-app-id",
        "secrets-environment",
    }
    for spec in inputs.values():
        assert spec["type"] == "string"
        assert spec["required"] is False
    assert inputs["oracle-path"]["default"] == ORACLE
    assert inputs["manifest-path"]["default"] == MANIFEST
    assert inputs["approver-app-id"]["default"] == ""


def test_secrets_environment_input_is_optional_and_empty_by_default():
    inputs = on_block(load())["workflow_call"]["inputs"]
    assert "secrets-environment" in inputs
    spec = inputs["secrets-environment"]
    assert spec["type"] == "string"
    assert spec["required"] is False
    assert spec["default"] == ""


def test_job_environment_is_driven_by_secrets_environment_input():
    gate = job()
    assert gate, "gating job not found or empty"
    assert "environment" in gate, "job must declare environment: for env secrets"
    environment = gate["environment"]
    assert isinstance(environment, str)
    assert "inputs.secrets-environment" in environment
    # Direct triggers carry no inputs: the expression must fall back to ''.
    assert re.search(r"\|\|\s*''\s*\}\}", environment)


def test_secrets_are_the_read_only_guard_app_only():
    secrets = on_block(load())["workflow_call"]["secrets"]
    assert set(secrets) == RULES_SECRETS
    assert all(s["required"] is False for s in secrets.values())


APPROVER_SECRET_RE = re.compile(r"secrets\.\w*APPROVER", re.IGNORECASE)


def test_approver_app_key_is_never_an_actions_secret():
    """The approver App's key must never reach the adopting repo's secrets."""
    assert APPROVER_SECRET_RE.search("${{ secrets.ORACLE_APPROVER_KEY }}")
    for path in (WORKFLOW, TEMPLATE):
        text = path.read_text(encoding="utf-8")
        assert not APPROVER_SECRET_RE.search(text), path
        assert "secrets.ORACLE_GUARD_APP_" not in text, path


def test_gating_job_cannot_be_skipped():
    gate = job()
    assert "if" not in gate, "a skipped job satisfies a required check"
    assert "needs" not in gate
    assert "strategy" not in gate, "a zero-leg matrix reports no check at all"


def test_permissions_are_read_only():
    assert load()["permissions"] == {"contents": "read"}
    assert job()["permissions"] == {"contents": "read", "checks": "read"}


def test_checkout_is_the_trusted_base_without_credentials():
    checkouts = [
        s for s in steps() if str(s.get("uses", "")).startswith("actions/checkout@")
    ]
    assert len(checkouts) == 1
    options = checkouts[0]["with"]
    assert options["persist-credentials"] is False
    assert options["fetch-depth"] == 0
    assert if_matches(
        options["ref"],
        "${{ github.event.pull_request.base.sha || github.event.merge_group.base_sha }}",
    ), "only the base is checked out; the PR is fetched as objects"


ALLOWED_USES = re.compile(
    r"(actions/checkout|actions/create-github-app-token)@[0-9a-f]{40}"
)


def test_only_sha_pinned_first_party_actions_are_used():
    uses = [str(s["uses"]) for s in steps() if "uses" in s]
    assert len(uses) == 2, uses
    assert all(ALLOWED_USES.fullmatch(u) for u in uses), uses
    assert not ALLOWED_USES.fullmatch("./.github/actions/x")
    assert not ALLOWED_USES.fullmatch("actions/checkout@v7")


def test_no_run_block_interpolates_expressions():
    blocks = run_blocks()
    assert len(blocks) >= 7
    assert not [b for b in blocks if EXPR_RE.search(b)]


# --- structural: never execute PR-head code ----------------------------------

EXEC_RE = re.compile(
    r"(?:^|[\s;&|(])(?:\./\S|\.\s+\S|source\s|bash\s|sh\s|python3?\b|node\b"
    r"|npm\b|npx\b|pixi\b|make\b|pip3?\b|uv\b|ruby\b|perl\b|pwsh\b|eval\b)",
    re.MULTILINE,
)
GIT_SUBCOMMAND_RE = re.compile(
    r"\bgit\b((?:\s+(?:-[cC]\s+\S+|-{1,2}[\w-]+(?:=\S+)?))*)\s+([a-z][\w-]*)"
)
ALLOWED_GIT = {"rev-parse", "merge-base", "diff", "cat-file", "ls-tree", "fetch"}


def executes_repo_code(run: str) -> bool:
    return EXEC_RE.search(run) is not None


def git_subcommands(run: str) -> set[str]:
    return {m.group(2) for m in GIT_SUBCOMMAND_RE.finditer(run)}


def test_exec_classifier_self_test():
    for bad in (
        "./tools/manifest.py",
        "python tools/manifest.py",
        "python3 -m x",
        "bash scripts/x.sh",
        "x; sh run.sh",
        ". ./env.sh",
        "source env.sh",
        "pixi run test",
        "make check",
        'eval "$x"',
    ):
        assert executes_repo_code(bad), bad
    for ok in (
        "git cat-file blob x | sha256sum",
        'echo "::error title=x::y"',
        'jq -r ".x" file',
        'gh api "repos/$REPO/rules/branches/$branch"',
        "set -euo pipefail",
    ):
        assert not executes_repo_code(ok), ok


def test_git_subcommand_classifier_self_test():
    assert git_subcommands("git --literal-pathspecs diff -z a b") == {"diff"}
    assert git_subcommands('git -c core.hooksPath=x checkout "$X"') == {"checkout"}
    assert git_subcommands("git -C dir rev-parse HEAD") == {"rev-parse"}
    assert git_subcommands("git submodule update; git lfs pull") == {"submodule", "lfs"}
    assert git_subcommands("echo gitx") == set()


def test_run_blocks_never_execute_repository_code():
    blocks = run_blocks()
    assert blocks, "no run blocks scanned"
    assert not [b for b in blocks if executes_repo_code(b)]
    used = set().union(*(git_subcommands(b) for b in blocks))
    assert used, "no git invocation found - classifier or workflow drifted"
    assert used <= ALLOWED_GIT, sorted(used - ALLOWED_GIT)


def test_fetch_never_materialises_the_pull_request():
    run = step(FETCH_STEP)["run"]
    assert "--no-recurse-submodules" in run
    assert "refs/oracle-guard/" in run
    assert "checkout" not in git_subcommands(run)


def test_every_scope_diff_overrides_submodule_ignore_settings():
    run = step(SCOPE_STEP)["run"]
    diffs = [line for line in run.splitlines() if re.search(r"\bgit\b.*\bdiff\b", line)]
    assert diffs, "no diff found in the scope step"
    assert all("--ignore-submodules=none" in line for line in diffs), diffs


def test_approval_never_reads_statuses_labels_or_markers():
    text = "\n".join(run_blocks())
    for forbidden in ("/statuses", "/status", "/labels", "reviews/audit-", "xmodel-"):
        assert forbidden not in text, forbidden
    run = step(APPROVAL_STEP)["run"]
    assert ".app.id == $id" in run
    assert ".head_sha == $sha" in run
    assert ".app.slug" not in run, "a slug is mutable; match the numeric App ID"
    assert str(GITHUB_ACTIONS_APP_ID) in run


# --- structural: fail-closed branches ----------------------------------------


def normalised_lines(run: str) -> list[str]:
    return [" ".join(line.split()) for line in run.splitlines() if line.strip()]


def negated_branches(run: str) -> list[tuple[str, list[str]]]:
    """(opener, top-level body) for every multi-line `if ! ...; then` branch."""
    lines = normalised_lines(run)
    found = []
    for index, line in enumerate(lines):
        if not (line.startswith("if ! ") and line.endswith("then")):
            continue
        depth, top = 1, []
        for inner in lines[index + 1 :]:
            if inner == "fi":
                depth -= 1
                if depth == 0:
                    break
            elif inner.startswith("if ") and inner.endswith("then"):
                depth += 1
            elif depth == 1 and not inner.startswith(("else", "elif")):
                top.append(inner)
        else:
            raise AssertionError(f"unterminated branch: {line}")
        found.append((line, top))
    return found


def fails_closed(body: list[str]) -> bool:
    return bool(body) and body[-1] == "exit 1" and "exit 0" not in body


def test_fail_closed_classifier_self_test():
    good = 'if ! x=$(gh api y); then\n  echo "::error::z"\n  exit 1\nfi\n'
    [(_, body)] = negated_branches(good)
    assert fails_closed(body)
    for bad in (
        good.replace("exit 1", "exit 0"),
        good.replace("exit 1", "echo ok"),
        good.replace("  exit 1\n", "  if [ a ]; then\n    exit 1\n  fi\n"),
    ):
        [(_, body)] = negated_branches(bad)
        assert not fails_closed(body), bad


def test_every_negated_branch_fails_closed():
    branches = [b for run in run_blocks() for b in negated_branches(run)]
    assert len(branches) >= 15, f"only {len(branches)} `if !` branches found"
    offenders = [opener for opener, body in branches if not fails_closed(body)]
    assert not offenders, offenders


def test_step_conditions():
    assert "if" not in step(FETCH_STEP)
    assert "if" not in step(SCOPE_STEP)
    assert if_matches(step(DECISION_STEP)["if"], "${{ !cancelled() }}")
    assert if_matches(
        step(MANIFEST_STEP)["if"], "steps.scope.outputs.changed == 'true'"
    )
    gated = "${{ !cancelled() && steps.scope.outputs.changed == 'true' }}"
    assert if_matches(step(APPROVAL_STEP)["if"], gated)
    assert if_matches(step(RULES_STEP)["if"], gated)
    assert step(SCOPE_STEP)["id"] == "scope"
    assert if_matches(
        step(DECISION_STEP)["env"]["CHANGED"], "${{ steps.scope.outputs.changed }}"
    )
    assert if_matches(
        step(MANIFEST_STEP)["env"]["CANDIDATE_SHA"],
        "${{ steps.scope.outputs.candidate }}",
    )


def continue_on_error_offenders(job_def: dict) -> list[str]:
    """Job/steps whose `continue-on-error` is anything but absent or literal false.

    Any string, including a `${{ }}` expression or the text "false", counts: a
    failing gate must never be able to turn green.
    """
    found = []
    if job_def.get("continue-on-error", False) is not False:
        found.append("job")
    for index, entry in enumerate(job_def.get("steps", [])):
        if entry.get("continue-on-error", False) is not False:
            found.append(str(entry.get("name", f"step[{index}]")))
    return found


def test_continue_on_error_classifier_self_test():
    base = {"steps": [{"name": "a", "run": "x"}, {"name": "b", "run": "y"}]}
    assert continue_on_error_offenders(base) == []
    explicit = {"continue-on-error": False, "steps": [{"continue-on-error": False}]}
    assert continue_on_error_offenders(explicit) == []
    for value in (True, "true", "false", "${{ always() }}", "${{ inputs.x }}"):
        mutated = copy.deepcopy(base)
        mutated["steps"][1]["continue-on-error"] = value
        assert continue_on_error_offenders(mutated) == ["b"], value
        assert continue_on_error_offenders({**base, "continue-on-error": value}) == [
            "job"
        ], value


def test_no_step_or_job_can_continue_on_error():
    job_def = job()
    gating = [FETCH_STEP, SCOPE_STEP, DECISION_STEP, MANIFEST_STEP, APPROVAL_STEP]
    gating.append(RULES_STEP)
    assert job_def, "oracle-guard job not found"
    assert len(steps()) >= len(gating), "step list is shorter than the gating steps"
    for name in gating:
        step(name)
    assert continue_on_error_offenders(job_def) == []


def test_rules_step_has_no_github_token_fallback():
    env = step(RULES_STEP)["env"]
    assert env["GH_TOKEN"] == "${{ steps.app-token.outputs.token }}"
    assert env["GUARD_APP_SLUG"] == "${{ steps.app-token.outputs.app-slug }}"
    assert not [v for v in env.values() if "github.token" in str(v)]


SECRET_REF_RE = re.compile(r"secrets\.|steps\.app-token\.")


def test_app_credentials_stay_out_of_the_checkout():
    """Only three steps see the App secrets or token, none inside the checkout."""
    holders = [s["name"] for s in steps() if SECRET_REF_RE.search(json.dumps(s))]
    assert sorted(holders) == sorted([MODE_STEP, MINT_STEP, RULES_STEP])
    for name in (MODE_STEP, RULES_STEP):
        assert step(name).get("working-directory") == "${{ runner.temp }}", name
    mint = step(MINT_STEP)["with"]
    # Read-only and repository-scoped: org rulesets are not read (see docs).
    assert set(mint) == {"client-id", "private-key", "permission-administration"}
    assert mint["permission-administration"] == "read"
    assert mint["client-id"] == "${{ secrets.ORACLE_GUARD_RULES_APP_CLIENT_ID }}"
    assert mint["private-key"] == "${{ secrets.ORACLE_GUARD_RULES_APP_PRIVATE_KEY }}"
    assert 'echo "::add-mask::$GH_TOKEN"' in step(RULES_STEP)["run"]


# --- template, docs, release wiring ------------------------------------------


def test_template_triggers_and_permissions():
    doc = load(TEMPLATE)
    on = on_block(doc)
    # No merge_group: there the PR's own edited copy of the stub would run.
    assert set(on) == {"pull_request_target"}
    assert trigger_filters(on) == []
    assert doc["permissions"] == {}
    caller = next(iter(doc["jobs"].values()))
    assert "if" not in caller
    assert caller["permissions"] == {"contents": "read", "checks": "read"}
    assert set(caller["secrets"]) == RULES_SECRETS
    assert set(caller["with"]) == {
        "oracle-path",
        "manifest-path",
        "required-check-names",
        "approver-app-id",
    }


def test_template_and_doc_mention_secrets_environment():
    template = TEMPLATE.read_text(encoding="utf-8")
    # Commented example only: the parsed `with` must not set it by default.
    assert re.search(r"^\s*#\s*secrets-environment:\s*oracle-guard\s*$", template, re.M)
    caller = next(iter(load(TEMPLATE)["jobs"].values()))
    assert "secrets-environment" not in caller["with"]
    doc = DOC.read_text(encoding="utf-8")
    assert "`secrets-environment`" in doc
    assert "Environment-scoped secrets" in doc


def test_template_pins_reusable_with_release_marker():
    text = TEMPLATE.read_text(encoding="utf-8")
    assert re.search(
        r"uses: Claire-s-Monster/ci-framework/\.github/workflows/"
        r"reusable-oracle-guard\.yml@v\d+\.\d+\.\d+\s+#\s*x-release-please-version",
        text,
    )
    config = json.loads(RELEASE_CONFIG.read_text(encoding="utf-8"))
    paths = {entry["path"] for entry in config["extra-files"]}
    assert TEMPLATE.relative_to(REPO_ROOT).as_posix() in paths


def test_doc_covers_the_standard():
    text = DOC.read_text(encoding="utf-8")
    for phrase in (
        "Threat model",
        "pull_request_target",
        "Require workflows to pass",
        "Plan availability is unconfirmed",
        "require_code_owner_review",
        "require_last_push_approval",
        "dismiss_stale_reviews_on_push",
        "required_approving_review_count",
        "Required approvals: at least 1",
        "#540",
        "Bypass list: empty",
        "Administration: read",
        "/.github/CODEOWNERS",
        "/.github/workflows/oracle-guard.yml",
        "MANIFEST.sha256",
        "skipped-check trap",
        "T1",
        "ORACLE_GUARD_RULES_APP_CLIENT_ID",
        "ORACLE_GUARD_RULES_APP_PRIVATE_KEY",
        "ORACLE_GUARD_APPROVER_APP_ID",
        "approver-app-id",
        "never be stored as an Actions secret",
        "code-owner review of the stub",
        "Organization administration: write",
        "refs/pull/",
        "Approver obligations",
        BYPASS_DOCS_URL,
        "Bypass actors are attested, not verified, here",
    ):
        assert phrase in text, phrase
    # The owner, not the approver App, attests the bypass list (#525).
    assert "#### Owner obligations" in text
    assert "write-level token" not in text
    approver_section = text.split("#### Approver obligations", 1)[1].split("####", 1)[0]
    assert "bypass_actors" not in approver_section
    # The guard no longer claims to verify bypass actors itself.
    assert "Cannot verify bypass actors" not in text
    assert "Cannot verify bypass actors" not in WORKFLOW.read_text(encoding="utf-8")
    assert "ORACLE_GUARD_APPROVER_APP_SLUG" not in text
    assert "approver-app-slug" not in text
    assert "(oracle-guard.md)" in DOCS_INDEX.read_text(encoding="utf-8")


# --- behavioural harness -----------------------------------------------------

BASH = shutil.which("bash")
GIT = shutil.which("git")
JQ = shutil.which("jq")
requires_git = pytest.mark.skipif(
    BASH is None or GIT is None, reason="bash and git are required"
)
requires_jq = pytest.mark.skipif(
    BASH is None or JQ is None, reason="bash and jq are required"
)


def test_behavioural_tools_present_in_ci():
    """The behavioural tests must not silently skip where the gate ships from."""
    if os.environ.get("CI") == "true":
        assert BASH and GIT and JQ, "bash, git and jq must exist on CI runners"


def base_env(tmp_path: Path) -> dict[str, str]:
    temp = tmp_path / "runner_temp"
    temp.mkdir(parents=True, exist_ok=True)
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "RUNNER_TEMP": str(temp),
        "GITHUB_OUTPUT": str(tmp_path / "github_output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "step_summary"),
    }


def run_script(
    script: str, cwd: Path, tmp_path: Path, env: dict[str, str]
) -> tuple[int, str, dict[str, str]]:
    """Run like GitHub's `bash --noprofile --norc -eo pipefail {0}`."""
    assert BASH is not None
    full = {**base_env(tmp_path), **env}
    Path(full["GITHUB_OUTPUT"]).write_text("", encoding="utf-8")
    proc = subprocess.run(  # noqa: S603
        [BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=cwd,
        env=full,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    outputs: dict[str, str] = {}
    for line in Path(full["GITHUB_OUTPUT"]).read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            outputs[key] = value
    return proc.returncode, proc.stdout + proc.stderr, outputs


class Repo:
    """A throwaway git repository driven through the real git binary."""

    def __init__(self, tmp_path: Path, name: str = "repo", init: bool = True) -> None:
        self.path = tmp_path / name
        self.path.mkdir()
        self.env = base_env(tmp_path)
        if init:
            self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        assert GIT is not None
        proc = subprocess.run(  # noqa: S603
            [GIT, "-C", str(self.path), "-c", "commit.gpgsign=false", *args],
            env={
                **self.env,
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid",
            },
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return proc.stdout.strip()

    def commit(self, files: dict[str, str | None], message: str = "c") -> str:
        for rel, content in files.items():
            target = self.path / rel
            if content is None:
                self.git("rm", "-q", "--", rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if content.startswith("->"):
                target.symlink_to(content[2:])
            else:
                target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def manifest_for(rows: dict[str, str]) -> str:
    return "".join(
        f"{sha(content)}  {path}\n" for path, content in sorted(rows.items())
    )


ROWS = {f"{ORACLE}rows.csv": "a,1\n", f"{ORACLE}docs/quote.txt": "exact quote\n"}


def oracle_files(rows: dict[str, str]) -> dict[str, str | None]:
    return {**rows, MANIFEST: manifest_for(rows)}


def scope_env(base: str, head: str, event: str) -> dict[str, str]:
    return {
        "EVENT_NAME": event,
        "BASE_SHA": base,
        "HEAD_SHA": head,
        "ORACLE_PATH": ORACLE,
        "MANIFEST_PATH": MANIFEST,
    }


def merge_candidate(repo: Repo, base: str, head: str) -> str | None:
    """What GitHub stores at refs/pull/N/merge: head merged into base."""
    try:
        tree = repo.git("merge-tree", "--write-tree", base, head).splitlines()[0]
    except subprocess.CalledProcessError:
        return None
    return repo.git("commit-tree", tree, "-p", base, "-p", head, "-m", "merge")


def run_scope(
    repo: Repo,
    tmp_path: Path,
    base: str,
    head: str,
    script: str = "",
    *,
    event: str = "pull_request_target",
    fetched_head: str = "",
    candidate: str | None = "",
):
    """Run the scope step as after the fetch step: refs/oracle-guard/* point at
    the fetched head and (for pull requests) the merge candidate.

    candidate="" builds the merge of head into base; None leaves it unfetched.
    The repository also stays checked out at the head, so the 5a77e13 script
    (which read HEAD) runs against the same fixtures.
    """
    repo.git("update-ref", "refs/oracle-guard/head", fetched_head or head)
    if candidate == "":
        candidate = merge_candidate(repo, base, head)
    if candidate:
        repo.git("update-ref", "refs/oracle-guard/candidate", candidate)
    return run_script(
        script or step(SCOPE_STEP)["run"],
        repo.path,
        tmp_path,
        scope_env(base, head, event),
    )


def pr_repo(
    tmp_path: Path, base_files: dict[str, str | None], head_files: dict[str, str | None]
) -> tuple[Repo, str, str]:
    repo = Repo(tmp_path)
    base = repo.commit({"README.md": "x\n", **base_files}, "base")
    repo.git("checkout", "-q", "-b", "pr")
    head = repo.commit(head_files, "head")
    return repo, base, head


# --- behavioural: scope step --------------------------------------------------


@requires_git
def test_scope_passes_when_repo_has_no_oracle(tmp_path: Path):
    """ci-framework itself: no oracle directory, so the early exit passes."""
    repo, base, head = pr_repo(tmp_path, {}, {"src/app.py": "print(1)\n"})
    code, out, outputs = run_scope(repo, tmp_path, base, head)
    assert code == 0, out
    assert outputs["changed"] == "false"
    assert "Oracle untouched" in out


@requires_git
def test_scope_ignores_non_oracle_and_sibling_paths(tmp_path: Path):
    repo, base, head = pr_repo(
        tmp_path,
        oracle_files(ROWS),
        {"tests/acceptance/oracle-extra/rows.csv": "z\n", "src/a.py": "x\n"},
    )
    code, out, outputs = run_scope(repo, tmp_path, base, head)
    assert code == 0, out
    assert outputs["changed"] == "false"


@requires_git
def test_scope_fails_when_oracle_changes_without_manifest(tmp_path: Path):
    repo, base, head = pr_repo(
        tmp_path, oracle_files(ROWS), {f"{ORACLE}rows.csv": "a,2\n"}
    )
    code, out, outputs = run_scope(repo, tmp_path, base, head)
    assert code != 0
    assert "title=Manifest not updated" in out
    assert "changed" not in outputs


@requires_git
def test_scope_fails_when_oracle_file_is_deleted_without_manifest(tmp_path: Path):
    repo, base, head = pr_repo(
        tmp_path, oracle_files(ROWS), {f"{ORACLE}docs/quote.txt": None}
    )
    code, out, _ = run_scope(repo, tmp_path, base, head)
    assert code != 0
    assert "title=Manifest not updated" in out


@requires_git
@pytest.mark.parametrize("manifest_only", [False, True])
def test_scope_reports_changed_when_manifest_moves(tmp_path: Path, manifest_only):
    new_rows = dict(ROWS) if manifest_only else {**ROWS, f"{ORACLE}rows.csv": "a,2\n"}
    head_files: dict[str, str | None] = {MANIFEST: manifest_for(new_rows) + "\n"}
    if not manifest_only:
        head_files = oracle_files(new_rows)
    repo, base, head = pr_repo(tmp_path, oracle_files(ROWS), head_files)
    code, out, outputs = run_scope(repo, tmp_path, base, head)
    assert code == 0, out
    assert outputs["changed"] == "true"
    merge = repo.git("rev-parse", "refs/oracle-guard/candidate")
    assert outputs["candidate"] == merge, "the manifest is verified on the merge"


@requires_git
def test_scope_diffs_against_the_merge_base_not_the_base_tip(tmp_path: Path):
    """An oracle change that landed on the base after the fork is not the PR's."""
    repo, fork, _ = pr_repo(tmp_path, oracle_files(ROWS), {"src/a.py": "x\n"})
    repo.git("checkout", "-q", "main")
    base = repo.commit(oracle_files({**ROWS, f"{ORACLE}new.csv": "n\n"}), "base moves")
    repo.git("checkout", "-q", "pr")
    head = repo.git("rev-parse", "HEAD")
    assert base != fork
    code, out, outputs = run_scope(repo, tmp_path, base, head)
    assert code == 0, out
    assert outputs["changed"] == "false"


STAGED = "".join(f"line {n}\n" for n in range(1, 11))


@requires_git
def test_scope_sees_oracle_changes_that_exist_only_in_the_merge(tmp_path: Path):
    """Codex G: the base renames a file into the oracle while the PR edits it.

    The PR head never touches the oracle, so a head-vs-merge-base diff says
    "untouched". The merge result puts the PR's edit inside the oracle, so the
    merge candidate diff against its own base must catch it.
    """
    repo, _, head = pr_repo(
        tmp_path,
        {"staging/rows.csv": STAGED, **oracle_files(ROWS)},
        {"staging/rows.csv": STAGED.replace("line 5", "line FIVE")},
    )
    repo.git("checkout", "-q", "main")
    moved = {**ROWS, f"{ORACLE}moved.csv": STAGED}
    base = repo.commit({"staging/rows.csv": None, **oracle_files(moved)}, "rename")
    repo.git("checkout", "-q", "pr")
    merge = merge_candidate(repo, base, head)
    assert merge is not None
    merged = repo.git("cat-file", "blob", f"{merge}:{ORACLE}moved.csv")
    assert "line FIVE" in merged, "fixture did not carry the edit into the oracle"
    code, out, outputs = run_scope(repo, tmp_path, base, head, candidate=merge)
    assert code != 0, out
    assert "title=Manifest not updated" in out
    assert "changed" not in outputs


@requires_git
def test_scope_fails_when_fetched_head_is_not_the_event_head(tmp_path: Path):
    repo, base, head = pr_repo(tmp_path, {}, {"a": "1\n"})
    code, out, _ = run_scope(repo, tmp_path, base, head, fetched_head=base)
    assert code != 0
    assert "title=Head moved" in out


@requires_git
def test_scope_fails_without_a_merge_candidate(tmp_path: Path):
    repo, base, head = pr_repo(tmp_path, {}, {"a": "1\n"})
    code, out, _ = run_scope(repo, tmp_path, base, head, candidate=None)
    assert code != 0
    assert "title=No merge candidate" in out


@requires_git
def test_scope_fails_on_a_stale_merge_candidate(tmp_path: Path):
    """refs/pull/N/merge lags a push: it must merge exactly the event head."""
    repo, base, old_head = pr_repo(tmp_path, {}, {"a": "1\n"})
    stale = merge_candidate(repo, base, old_head)
    head = repo.commit({"a": "2\n"}, "newer push")
    code, out, _ = run_scope(repo, tmp_path, base, head, candidate=stale)
    assert code != 0
    assert "title=Stale merge candidate" in out


@requires_git
def test_scope_merge_group_uses_the_group_head_as_candidate(tmp_path: Path):
    repo = Repo(tmp_path)
    base = repo.commit({"README.md": "x\n", **oracle_files(ROWS)}, "base")
    head = repo.commit(oracle_files({**ROWS, f"{ORACLE}rows.csv": "a,2\n"}), "group")
    code, out, outputs = run_scope(
        repo, tmp_path, base, head, event="merge_group", candidate=None
    )
    assert code == 0, out
    assert outputs == {"candidate": head, "changed": "true"}


@requires_git
def test_scope_merge_group_head_must_descend_from_the_base(tmp_path: Path):
    repo, base, head = pr_repo(tmp_path, {}, {"a": "1\n"})
    repo.git("checkout", "-q", "main")
    other = repo.commit({"b": "1\n"}, "base moves")
    repo.git("checkout", "-q", "pr")
    code, out, _ = run_scope(
        repo, tmp_path, other, head, event="merge_group", candidate=None
    )
    assert code != 0
    assert "title=Bad merge group" in out
    assert base != other


GITMODULES = f'[submodule "sub"]\n\tpath = {ORACLE}sub\n\turl = ./sub\n\tignore = all\n'


@requires_git
def test_scope_sees_a_gitlink_hidden_by_submodule_ignore(tmp_path: Path):
    """Codex D: `.gitmodules` ignore=all must not hide an oracle gitlink move."""
    repo = Repo(tmp_path)
    repo.commit({"README.md": "x\n", ".gitmodules": GITMODULES, **oracle_files(ROWS)})
    gitlink = f"{ORACLE}sub"
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},{gitlink}")
    repo.git("commit", "-q", "-m", "add submodule")
    base = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "-b", "pr")
    repo.git("update-index", "--cacheinfo", f"160000,{'2' * 40},{gitlink}")
    repo.git("commit", "-q", "-m", "move submodule")
    head = repo.git("rev-parse", "HEAD")
    code, out, outputs = run_scope(repo, tmp_path, base, head)
    assert code != 0, out
    assert "title=Manifest not updated" in out
    assert "changed" not in outputs


EVIL = f"{ORACLE}evil\n::error title=forged::pwned.csv"


def forged(out: str) -> list[str]:
    return [
        line for line in out.splitlines() if line.startswith("::error title=forged")
    ]


def test_forged_classifier_self_test():
    assert forged("ok\n::error title=forged::x\n")
    assert not forged("::error title=Not in manifest::a?::error title=forged::x")


@requires_git
def test_scope_escapes_control_characters_in_paths(tmp_path: Path):
    """Codex J: a newline in a file name must not start a workflow command."""
    new_rows = {**ROWS, EVIL: "x\n"}
    repo, base, head = pr_repo(tmp_path, oracle_files(ROWS), oracle_files(new_rows))
    code, out, _ = run_scope(repo, tmp_path, base, head)
    assert code == 0, out
    assert "evil" in out
    assert not forged(out), out


@requires_git
@pytest.mark.parametrize(
    "field", ["BASE_SHA", "HEAD_SHA", "ORACLE_PATH", "MANIFEST_PATH"]
)
def test_scope_fails_closed_on_missing_configuration(tmp_path: Path, field: str):
    repo, base, head = pr_repo(tmp_path, {}, {"a": "1\n"})
    repo.git("update-ref", "refs/oracle-guard/head", head)
    env = {**scope_env(base, head, "pull_request_target"), field: ""}
    code, _, outputs = run_script(step(SCOPE_STEP)["run"], repo.path, tmp_path, env)
    assert code != 0
    assert "changed" not in outputs


@requires_git
def test_scope_fails_closed_on_unknown_base(tmp_path: Path):
    repo, _, head = pr_repo(tmp_path, {}, {"a": "1\n"})
    code, out, _ = run_scope(repo, tmp_path, "0" * 40, head)
    assert code != 0
    assert "title=No merge base" in out


# --- behavioural: scope decision ----------------------------------------------


def run_decision(tmp_path: Path, changed: str, script: str = ""):
    run = script or step(DECISION_STEP)["run"]
    return run_script(run, tmp_path, tmp_path, {"CHANGED": changed})


@pytest.mark.parametrize("changed", ["true", "false"])
def test_decision_accepts_an_explicit_scope_result(tmp_path: Path, changed: str):
    code, out, _ = run_decision(tmp_path, changed)
    assert code == 0, out


@pytest.mark.parametrize("changed", ["", "garbage", "TRUE", " true", "true "])
def test_decision_fails_without_an_explicit_scope_result(tmp_path: Path, changed):
    """Codex C: an unset or invalid output must not leave the job green."""
    code, out, _ = run_decision(tmp_path, changed)
    assert code != 0
    assert "title=No scope result" in out


@requires_git
def test_scope_early_exit_without_output_fails_the_job(tmp_path: Path):
    """An `exit 0` before the scope writes `changed` must still fail the job."""
    script = step(SCOPE_STEP)["run"]
    mutated = script.replace("set -euo pipefail\n", "set -euo pipefail\nexit 0\n", 1)
    assert mutated != script
    repo, base, head = pr_repo(
        tmp_path, oracle_files(ROWS), {f"{ORACLE}rows.csv": "a,2\n"}
    )
    code, _, outputs = run_scope(repo, tmp_path, base, head, mutated)
    assert code == 0, "harness failed to observe the injected `exit 0`"
    assert "changed" not in outputs
    code, out, _ = run_decision(tmp_path / "decision", outputs.get("changed", ""))
    assert code != 0, "a scope step that reported nothing left the job green"
    assert "title=No scope result" in out


def test_decision_harness_observes_an_injected_early_exit(tmp_path: Path):
    script = step(DECISION_STEP)["run"]
    mutated = "exit 0\n" + script
    assert run_decision(tmp_path / "a", "")[0] != 0
    assert run_decision(tmp_path / "b", "", mutated)[0] == 0


# --- behavioural: fetch step ----------------------------------------------------

PR_NUMBER = "7"
QUEUE_REF = "refs/heads/gh-readonly-queue/main/pr-7-abc"


def fetch_setup(tmp_path: Path) -> tuple[Repo, Repo, str, str, str]:
    """An origin holding refs/pull/7/{head,merge} and a clone at the base only."""
    new_rows = {**ROWS, f"{ORACLE}rows.csv": "a,2\n"}
    origin, base, head = pr_repo(tmp_path, oracle_files(ROWS), oracle_files(new_rows))
    merge = merge_candidate(origin, base, head)
    assert merge is not None
    origin.git("update-ref", f"refs/pull/{PR_NUMBER}/head", head)
    origin.git("update-ref", f"refs/pull/{PR_NUMBER}/merge", merge)
    origin.git("update-ref", QUEUE_REF, head)
    origin.git("checkout", "-q", "main")
    origin.git("branch", "-q", "-D", "pr")
    clone = Repo(tmp_path, "clone", init=False)
    origin.git("clone", "-q", str(origin.path), str(clone.path))
    clone.git("checkout", "-q", "--detach", base)
    return origin, clone, base, head, merge


def run_fetch(clone: Repo, tmp_path: Path, **over: str):
    env = {
        "EVENT_NAME": "pull_request_target",
        "PR_NUMBER": PR_NUMBER,
        "MERGE_GROUP_HEAD_REF": "",
        "GH_TOKEN": "",
        "SERVER_URL": "https://github.com",
        **over,
    }
    return run_script(step(FETCH_STEP)["run"], clone.path, tmp_path, env)


@requires_git
def test_fetch_reads_a_fork_pr_without_checking_it_out(tmp_path: Path):
    """Codex H: the guard needs only objects, so the head is never checked out."""
    _, clone, base, head, merge = fetch_setup(tmp_path)
    code, out, _ = run_fetch(clone, tmp_path)
    assert code == 0, out
    assert clone.git("rev-parse", "refs/oracle-guard/head") == head
    assert clone.git("rev-parse", "refs/oracle-guard/candidate") == merge
    assert clone.git("rev-parse", "HEAD") == base, "the worktree must stay the base"
    assert (clone.path / ORACLE / "rows.csv").read_text(encoding="utf-8") == "a,1\n"
    # The rest of the job runs on those objects alone.
    code, out, outputs = run_script(
        step(SCOPE_STEP)["run"],
        clone.path,
        tmp_path,
        scope_env(base, head, "pull_request_target"),
    )
    assert code == 0, out
    assert outputs == {"candidate": merge, "changed": "true"}
    code, out, _ = run_script(
        step(MANIFEST_STEP)["run"],
        clone.path,
        tmp_path,
        {"CANDIDATE_SHA": merge, "ORACLE_PATH": ORACLE, "MANIFEST_PATH": MANIFEST},
    )
    assert code == 0, out


@requires_git
def test_fetch_merge_group_reads_the_queue_head(tmp_path: Path):
    _, clone, _, head, _ = fetch_setup(tmp_path)
    code, out, _ = run_fetch(
        clone,
        tmp_path,
        EVENT_NAME="merge_group",
        PR_NUMBER="",
        MERGE_GROUP_HEAD_REF=QUEUE_REF,
    )
    assert code == 0, out
    assert clone.git("rev-parse", "refs/oracle-guard/head") == head


@requires_git
def test_fetch_masks_the_token_and_never_prints_it(tmp_path: Path):
    _, clone, _, _, _ = fetch_setup(tmp_path)
    token = "s3cr3t-token-value"  # pragma: allowlist secret
    code, out, _ = run_fetch(clone, tmp_path, GH_TOKEN=token)
    assert code == 0, out
    assert "::add-mask::" in out
    assert token not in out
    assert "extraheader" not in clone.git("config", "--list", "--local")


@requires_git
@pytest.mark.parametrize(
    ("over", "title"),
    [
        ({"PR_NUMBER": ""}, "Missing event data"),
        ({"PR_NUMBER": "7 x"}, "Missing event data"),
        ({"PR_NUMBER": "8"}, "Cannot fetch the pull request"),
        (
            {"EVENT_NAME": "merge_group", "MERGE_GROUP_HEAD_REF": ""},
            "Missing event data",
        ),
    ],
)
def test_fetch_fails_closed(tmp_path: Path, over, title: str):
    _, clone, _, _, _ = fetch_setup(tmp_path)
    code, out, _ = run_fetch(clone, tmp_path, **over)
    assert code != 0, out
    assert title in out


@requires_git
def test_fetch_fails_closed_without_a_merge_ref(tmp_path: Path):
    """No refs/pull/N/merge (a conflicted PR) is a failure, not a head-only pass."""
    origin, clone, _, _, _ = fetch_setup(tmp_path)
    origin.git("update-ref", "-d", f"refs/pull/{PR_NUMBER}/merge")
    code, out, _ = run_fetch(clone, tmp_path)
    assert code != 0, out
    assert "title=Cannot fetch the pull request" in out


# --- behavioural: manifest step -----------------------------------------------


def run_manifest(repo: Repo, tmp_path: Path, script: str = ""):
    env = {
        "CANDIDATE_SHA": repo.git("rev-parse", "HEAD"),
        "ORACLE_PATH": ORACLE,
        "MANIFEST_PATH": MANIFEST,
    }
    return run_script(script or step(MANIFEST_STEP)["run"], repo.path, tmp_path, env)


def manifest_repo(tmp_path: Path, files: dict[str, str | None]) -> Repo:
    repo = Repo(tmp_path)
    repo.commit(files)
    return repo


@requires_git
def test_manifest_passes_when_every_hash_matches(tmp_path: Path):
    repo = manifest_repo(tmp_path, oracle_files(ROWS))
    code, out, _ = run_manifest(repo, tmp_path)
    assert code == 0, out
    assert "all 2 oracle file(s)" in out


@requires_git
@pytest.mark.parametrize(
    ("mutate", "title"),
    [
        (lambda f: {**f, f"{ORACLE}rows.csv": "tampered\n"}, "Hash mismatch"),
        (lambda f: {**f, f"{ORACLE}extra.csv": "e\n"}, "Not in manifest"),
        (
            lambda f: {**f, MANIFEST: f[MANIFEST] + f"{sha('g')}  {ORACLE}gone.csv\n"},
            "Listed but missing",
        ),
        (lambda f: {**f, MANIFEST: f[MANIFEST] + "not a manifest line\n"}, "Malformed"),
        (
            lambda f: {**f, MANIFEST: f[MANIFEST] + f"{sha('r')}  README.md\n"},
            "outside oracle",
        ),
        (
            lambda f: {**f, MANIFEST: f[MANIFEST] + f[MANIFEST].splitlines()[0] + "\n"},
            "Duplicate manifest entry",
        ),
        (lambda f: {**f, f"{ORACLE}link.csv": "->rows.csv"}, "Not a regular file"),
        # a symlink's blob is its target text, which can spell a valid manifest.
        (lambda f: {**f, MANIFEST: "->" + f[MANIFEST]}, "Manifest not a regular file"),
        (lambda f: {k: v for k, v in f.items() if k != MANIFEST}, "Manifest missing"),
    ],
)
def test_manifest_fails_closed(tmp_path: Path, mutate, title: str):
    repo = manifest_repo(tmp_path, mutate(dict(oracle_files(ROWS))))
    code, out, _ = run_manifest(repo, tmp_path)
    assert code != 0, out
    assert title in out


@requires_git
@pytest.mark.parametrize("candidate", ["", "HEAD", "not-a-sha"])
def test_manifest_fails_closed_without_a_candidate(tmp_path: Path, candidate: str):
    repo = manifest_repo(tmp_path, oracle_files(ROWS))
    env = {"CANDIDATE_SHA": candidate, "ORACLE_PATH": ORACLE, "MANIFEST_PATH": MANIFEST}
    code, out, _ = run_script(step(MANIFEST_STEP)["run"], repo.path, tmp_path, env)
    assert code != 0, out
    assert "title=No merge candidate" in out


@requires_git
def test_manifest_escapes_control_characters_in_paths(tmp_path: Path):
    """Codex J: an unlisted file with a newline in its name stays one line."""
    repo = manifest_repo(tmp_path, {**oracle_files(ROWS), EVIL: "x\n"})
    code, out, _ = run_manifest(repo, tmp_path)
    assert code != 0, out
    assert "title=Not in manifest" in out
    assert not forged(out), out


@requires_git
def test_manifest_harness_observes_an_injected_early_exit(tmp_path: Path):
    script = step(MANIFEST_STEP)["run"]
    mutated = script.replace("set -euo pipefail\n", "set -euo pipefail\nexit 0\n", 1)
    files = {**oracle_files(ROWS), f"{ORACLE}rows.csv": "tampered\n"}
    repo = manifest_repo(tmp_path, files)
    assert run_manifest(repo, tmp_path)[0] != 0
    assert run_manifest(repo, tmp_path, mutated)[0] == 0


@requires_git
@pytest.mark.parametrize("oracle", ["tests/x[y]/", "tests/x*/"])
def test_manifest_lists_the_oracle_path_literally(tmp_path: Path, oracle: str):
    """Glob characters in oracle-path must not hide files from the coverage check.

    With an empty manifest, a file under the literal directory must be caught,
    and a sibling the glob would match must not be listed.
    """
    manifest = f"{oracle}MANIFEST.sha256"
    files: dict[str, str | None] = {
        f"{oracle}rows.csv": "a,1\n",
        manifest: "",
        "tests/xy/other.csv": "o\n",
    }
    repo = manifest_repo(tmp_path, files)
    env = {
        "CANDIDATE_SHA": repo.git("rev-parse", "HEAD"),
        "ORACLE_PATH": oracle,
        "MANIFEST_PATH": manifest,
    }
    code, out, _ = run_script(step(MANIFEST_STEP)["run"], repo.path, tmp_path, env)
    assert code != 0, out
    assert f"title=Not in manifest::{oracle}rows.csv" in out
    assert "tests/xy/" not in out


def doc_manifest_command() -> str:
    blocks = re.findall(r"```bash\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    found = [b for b in blocks if f"> {MANIFEST}" in b]
    assert len(found) == 1, "expected one documented manifest command"
    return found[0]


@requires_git
def test_doc_manifest_command_hashes_committed_blobs(tmp_path: Path):
    """A CRLF checkout must still yield a manifest the guard accepts."""
    repo = Repo(tmp_path)
    repo.commit({".gitattributes": f"{ORACLE}** text eol=crlf\n", **ROWS})
    for rel in ROWS:
        (repo.path / rel).unlink()
    repo.git("checkout", "--", ".")
    assert b"\r\n" in (repo.path / f"{ORACLE}rows.csv").read_bytes()
    code, out, _ = run_script(doc_manifest_command(), repo.path, tmp_path, {})
    assert code == 0, out
    repo.git("add", "--", MANIFEST)
    repo.git("commit", "-q", "-m", "manifest")
    code, out, _ = run_manifest(repo, tmp_path)
    assert code == 0, out
    assert "all 2 oracle file(s)" in out


# --- behavioural: stub gh -----------------------------------------------------

FAKE_GH = """#!/usr/bin/env bash
endpoint=""
paginate=0
for arg in "$@"; do
  case "$arg" in
    --paginate) paginate=1 ;;
    api | -*) ;;
    *) endpoint="$arg" ;;
  esac
done
printf '%s\\n' "$*" >> "$FAKE_GH_DIR/calls.log"
key="${endpoint%%\\?*}"
key="${key//\\//_}"
if [ ! -f "$FAKE_GH_DIR/$key.json" ]; then
  echo "fake gh: no fixture for $endpoint" >&2
  exit 1
fi
if [ "$paginate" -eq 0 ] && [ -f "$FAKE_GH_DIR/$key.first.json" ]; then
  cat "$FAKE_GH_DIR/$key.first.json"
  exit 0
fi
cat "$FAKE_GH_DIR/$key.json"
"""


class Pages(list[object]):
    """A paged fixture: the stub serves every page only when --paginate is set."""


def fake_gh(tmp_path: Path, fixtures: dict[str, object]) -> dict[str, str]:
    """Install a stub `gh` serving `fixtures` (endpoint -> JSON, raw str or Pages)."""
    directory = tmp_path / "fake_gh"
    directory.mkdir(parents=True)
    gh = directory / "gh"
    gh.write_text(FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    for endpoint, body in fixtures.items():
        name = endpoint.replace("/", "_")
        if isinstance(body, Pages):
            text = "\n".join(json.dumps(page) for page in body)
            (directory / f"{name}.first.json").write_text(json.dumps(body[0]))
        else:
            text = body if isinstance(body, str) else json.dumps(body)
        (directory / f"{name}.json").write_text(text)
    return {
        "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}",
        "FAKE_GH_DIR": str(directory),
    }


HEAD = "a" * 40
RUNS_ENDPOINT = f"repos/o/r/commits/{HEAD}/check-runs"


def check_run(
    name: str,
    app_id: int,
    conclusion: str | None,
    run_id: int,
    *,
    slug: str = SLUG,
    head_sha: str = HEAD,
) -> dict:
    return {
        "id": run_id,
        "name": name,
        "head_sha": head_sha,
        "conclusion": conclusion,
        "app": {"id": app_id, "slug": slug},
    }


def run_approval(tmp_path: Path, runs: object, script: str = "", **overrides: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    env = {
        **fake_gh(tmp_path, {RUNS_ENDPOINT: runs} if runs is not None else {}),
        "GH_TOKEN": "t",
        "REPO": "o/r",
        "HEAD_SHA": HEAD,
        "APPROVER_APP_ID": str(APP_ID),
        "REQUIRED_CHECK_NAMES": CHECK_NAMES,
        **overrides,
    }
    return run_script(script or step(APPROVAL_STEP)["run"], tmp_path, tmp_path, env)


APPROVED = {
    "check_runs": [
        check_run("oracle-audit", APP_ID, "success", 1),
        check_run("cross-model-review", APP_ID, "success", 2),
    ]
}


@requires_jq
def test_approval_passes_with_both_app_check_runs(tmp_path: Path):
    code, out, _ = run_approval(tmp_path, APPROVED)
    assert code == 0, out


@requires_jq
def test_approval_reads_every_page(tmp_path: Path):
    pages = Pages({"check_runs": [run]} for run in APPROVED["check_runs"])
    code, out, _ = run_approval(tmp_path / "paged", pages)
    assert code == 0, out
    # Without --paginate the stub serves page one only, so the gate must fail.
    script = step(APPROVAL_STEP)["run"]
    unpaged = script.replace("gh api --paginate ", "gh api ", 1)
    assert unpaged != script
    code, out, _ = run_approval(tmp_path / "unpaged", pages, unpaged)
    assert code != 0, "the stub served every page without --paginate"
    assert "title=Approval missing" in out


@requires_jq
@pytest.mark.parametrize(
    "runs",
    [
        # github-actions can be written by any workflow.
        [
            check_run(
                "oracle-audit",
                GITHUB_ACTIONS_APP_ID,
                "success",
                1,
                slug="github-actions",
            )
        ],
        # another App does not count, even under the approver's slug (Codex E).
        [check_run("oracle-audit", 9, "success", 1)],
        # a run for another commit does not count (Codex E).
        [check_run("oracle-audit", APP_ID, "success", 1, head_sha="b" * 40)],
        # the latest run per name decides.
        [
            check_run("oracle-audit", APP_ID, "success", 1),
            check_run("oracle-audit", APP_ID, "failure", 9),
        ],
        # still running.
        [check_run("oracle-audit", APP_ID, None, 1)],
        [],
    ],
)
def test_approval_fails_without_a_successful_app_run(tmp_path: Path, runs):
    review = check_run("cross-model-review", APP_ID, "success", 5)
    code, out, _ = run_approval(tmp_path, {"check_runs": [*runs, review]})
    assert code != 0
    assert "title=Approval missing" in out


@requires_jq
@pytest.mark.parametrize(
    ("override", "title"),
    [
        ({"APPROVER_APP_ID": ""}, "No approver App"),
        ({"APPROVER_APP_ID": SLUG}, "Invalid approver App ID"),
        ({"APPROVER_APP_ID": "0"}, "Invalid approver App ID"),
        ({"APPROVER_APP_ID": "42 "}, "Invalid approver App ID"),
        (
            {"APPROVER_APP_ID": str(GITHUB_ACTIONS_APP_ID)},
            "Approver cannot be github-actions",
        ),
        ({"HEAD_SHA": ""}, "Missing event data"),
        ({"REQUIRED_CHECK_NAMES": " , "}, "No required checks"),
    ],
)
def test_approval_fails_closed_on_configuration(tmp_path: Path, override, title):
    code, out, _ = run_approval(tmp_path, APPROVED, **override)
    assert code != 0
    assert title in out


@requires_jq
def test_approval_fails_closed_when_the_api_fails(tmp_path: Path):
    code, out, _ = run_approval(tmp_path, None)
    assert code != 0
    assert "title=Cannot read check-runs" in out


@requires_jq
def test_approval_fails_closed_on_invalid_json(tmp_path: Path):
    code, out, _ = run_approval(tmp_path, "<html>")
    assert code != 0
    assert "title=Cannot parse check-runs" in out


@requires_jq
def test_approval_harness_observes_an_injected_early_exit(tmp_path: Path):
    script = step(APPROVAL_STEP)["run"]
    mutated = script.replace("set -euo pipefail\n", "set -euo pipefail\nexit 0\n", 1)
    assert run_approval(tmp_path / "a", {"check_runs": []})[0] != 0
    assert run_approval(tmp_path / "b", {"check_runs": []}, mutated)[0] == 0


# --- behavioural: branch-rules step -------------------------------------------

GOOD_FLAGS = {
    "require_code_owner_review": True,
    "require_last_push_approval": True,
    "dismiss_stale_reviews_on_push": True,
    "required_approving_review_count": 1,
}
RULES_ENDPOINT = "repos/o/r/rules/branches/main"


def rules_fixtures(
    *,
    flags: dict | None = None,
    integration: int = APP_ID,
    bypass: object = (),
    hide_bypass: bool = False,
    source: str = "Repository",
    enforcement: str | None = "active",
    guard_id: int = GUARD_APP_ID,
) -> dict[str, object]:
    origin = {"ruleset_source_type": source, "ruleset_source": "o", "ruleset_id": 7}
    if source == "Repository":
        origin["ruleset_source"] = "o/r"
    checks = [
        {"context": name.strip(), "integration_id": integration}
        for name in CHECK_NAMES.split(",")
    ]
    rules = [
        {
            "type": "pull_request",
            **origin,
            "parameters": {**GOOD_FLAGS, **(flags or {})},
        },
        {
            "type": "required_status_checks",
            **origin,
            "parameters": {"required_status_checks": checks},
        },
    ]
    ruleset: dict[str, object] = {"id": 7, "name": "protect"}
    if not hide_bypass:
        # A tuple is a list of actors; anything else is served verbatim.
        ruleset["bypass_actors"] = list(bypass) if isinstance(bypass, tuple) else bypass
    if enforcement is not None:
        ruleset["enforcement"] = enforcement
    endpoint = "repos/o/r/rulesets/7" if source == "Repository" else "orgs/o/rulesets/7"
    return {
        RULES_ENDPOINT: rules,
        endpoint: ruleset,
        f"apps/{GUARD_SLUG}": {"id": guard_id, "slug": GUARD_SLUG},
    }


def run_rules(tmp_path: Path, fixtures: dict[str, object], script: str = "", **over):
    tmp_path.mkdir(parents=True, exist_ok=True)
    env = {
        **fake_gh(tmp_path, fixtures),
        "GH_TOKEN": "app-token",  # pragma: allowlist secret
        "APP_MODE": "true",
        "REPO": "o/r",
        "BASE_REF": "refs/heads/main",
        "APPROVER_APP_ID": str(APP_ID),
        "GUARD_APP_SLUG": GUARD_SLUG,
        "REQUIRED_CHECK_NAMES": CHECK_NAMES,
        **over,
    }
    return run_script(script or step(RULES_STEP)["run"], tmp_path, tmp_path, env)


def gh_calls(tmp_path: Path) -> str:
    log = tmp_path / "fake_gh" / "calls.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


ATTESTED_LINE = (
    "Bypass actors: not visible to any token in this design; the repository owner "
    "attests the bypass list is empty, and it is not verified here."
)


def step_summary(tmp_path: Path) -> str:
    path = tmp_path / "step_summary"
    return path.read_text(encoding="utf-8") if path.exists() else ""


@requires_jq
def test_rules_pass_for_a_compliant_repository_ruleset(tmp_path: Path):
    """A visible, empty bypass_actors array passes.

    This already passed on ad68579; it now also fails there because the
    step summary lacked the attestation line.
    """
    code, out, _ = run_rules(tmp_path, rules_fixtures())
    assert code == 0, out
    assert "--method" not in gh_calls(tmp_path), "the rules check must only read"
    assert ATTESTED_LINE in step_summary(tmp_path)


@requires_jq
def test_rules_pass_with_one_required_approval(tmp_path: Path):
    """#540: required_approving_review_count == 1 satisfies the rules check."""
    flags = {"required_approving_review_count": 1}
    code, out, _ = run_rules(tmp_path, rules_fixtures(flags=flags))
    assert code == 0, out


@requires_jq
def test_rules_fail_with_zero_required_approvals(tmp_path: Path):
    """#540: count 0 with all three booleans true must fail.

    GitHub let a sole-code-owner author merge with zero approvals (rule suite
    5671195839, hb-market-connector #401).
    """
    flags = {"required_approving_review_count": 0}
    code, out, _ = run_rules(tmp_path, rules_fixtures(flags=flags))
    assert code != 0, out
    assert "title=Code-owner review not enforced" in out
    assert "required_approving_review_count" in out


@requires_jq
def test_rules_fail_when_the_approval_count_is_missing(tmp_path: Path):
    """#540: a missing count is treated as 0."""
    fixtures = rules_fixtures()
    rules = cast("list[dict[str, dict[str, object]]]", fixtures[RULES_ENDPOINT])
    for rule in rules:
        rule["parameters"].pop("required_approving_review_count", None)
    code, out, _ = run_rules(tmp_path, fixtures)
    assert code != 0, out
    assert "title=Code-owner review not enforced" in out


@requires_jq
@pytest.mark.parametrize("count", ["0", "1", True, [], None], ids=repr)
def test_rules_fail_when_the_approval_count_is_not_a_number(tmp_path: Path, count):
    """#540: jq orders strings, booleans-as-true and arrays above numbers, so a
    non-numeric count must not satisfy ``>= 1``."""
    flags = {"required_approving_review_count": count}
    code, out, _ = run_rules(tmp_path, rules_fixtures(flags=flags))
    assert code != 0, out
    assert "title=Code-owner review not enforced" in out


@requires_jq
@pytest.mark.parametrize(
    "fixtures",
    [rules_fixtures(hide_bypass=True), rules_fixtures(bypass=None)],
    ids=["absent", "null"],
)
def test_rules_pass_when_bypass_actors_are_not_visible(tmp_path: Path, fixtures):
    """GitHub returns bypass_actors only with write access to the ruleset.

    The read-only guard token never sees it, so absence must not fail: the
    repository owner attests the bypass list is empty and the guard does not
    verify it (docs/oracle-guard.md, "Owner obligations").
    On ad68579 this failed with "Cannot verify bypass actors".
    """
    code, out, _ = run_rules(tmp_path, fixtures)
    assert code == 0, out
    assert "title=" not in out
    assert ATTESTED_LINE in step_summary(tmp_path)


@requires_jq
def test_rules_fail_on_visible_bypass_actors(tmp_path: Path):
    """A bypass actor the guard can see still fails, with its own error.

    On ad68579 this ruleset was only left out of the count, so the job failed
    with "Code-owner review not enforced" and never named the bypass actor.
    """
    actor = {"actor_type": "RepositoryRole", "actor_id": 5}
    code, out, _ = run_rules(tmp_path, rules_fixtures(bypass=(actor,)))
    assert code != 0, out
    assert "title=Ruleset has bypass actors" in out
    assert "title=Code-owner review not enforced" in out


@requires_jq
@pytest.mark.parametrize("enforcement", ["evaluate", "disabled", None])
def test_rules_fail_on_an_inactive_ruleset_with_hidden_bypass(
    tmp_path: Path, enforcement: str | None
):
    """Accepting a hidden bypass list must not let an inactive ruleset count.

    On ad68579 this failed earlier, with "Cannot verify bypass actors", so the
    enforcement check was never reached.
    """
    fixtures = rules_fixtures(hide_bypass=True, enforcement=enforcement)
    code, out, _ = run_rules(tmp_path, fixtures)
    assert code != 0, out
    assert "title=Ruleset not enforced" in out
    assert "title=Code-owner review not enforced" in out
    assert "title=Check not pinned to App" in out


@requires_jq
def test_rules_do_not_count_org_rulesets(tmp_path: Path):
    """Codex I: org ruleset bypass actors need Organization administration: write.

    The guard App stays read-only, so an org ruleset never satisfies the gate.
    """
    code, out, _ = run_rules(tmp_path, rules_fixtures(source="Organization"))
    assert code != 0, out
    assert "title=Org ruleset not counted" in out
    assert "title=Code-owner review not enforced" in out
    assert "orgs/" not in gh_calls(tmp_path)


@requires_jq
@pytest.mark.parametrize(
    ("fixtures", "title"),
    [
        # a visible bypass_actors must be an array (fails differently on ad68579).
        (rules_fixtures(bypass="hidden"), "Cannot parse ruleset"),
        (rules_fixtures(bypass={"actor_id": 5}), "Cannot parse ruleset"),
        (
            rules_fixtures(bypass=({"actor_type": "RepositoryRole", "actor_id": 5},)),
            "Ruleset has bypass actors",
        ),
        (
            rules_fixtures(flags={"require_last_push_approval": False}),
            "Code-owner review not enforced",
        ),
        (
            rules_fixtures(flags={"dismiss_stale_reviews_on_push": False}),
            "Code-owner review not enforced",
        ),
        (
            rules_fixtures(flags={"require_code_owner_review": False}),
            "Code-owner review not enforced",
        ),
        # #540: zero required approvals let a sole-code-owner author merge alone.
        (
            rules_fixtures(flags={"required_approving_review_count": 0}),
            "Code-owner review not enforced",
        ),
        (rules_fixtures(integration=15368), "Check not pinned to App"),
        # only an active ruleset is enforced; evaluate/disabled/unknown never count.
        (rules_fixtures(enforcement="evaluate"), "Code-owner review not enforced"),
        (rules_fixtures(enforcement="disabled"), "Check not pinned to App"),
        (rules_fixtures(enforcement=None), "Code-owner review not enforced"),
        (rules_fixtures(source="Enterprise"), "Unknown ruleset source"),
        # Codex A: the guard App's key is an Actions secret, so it can't approve.
        (rules_fixtures(guard_id=APP_ID), "Guard App is the approver App"),
        (
            {**rules_fixtures(), RULES_ENDPOINT: []},
            "Code-owner review not enforced",
        ),
        (
            {k: v for k, v in rules_fixtures().items() if k != RULES_ENDPOINT},
            "Cannot read branch rules",
        ),
        ({}, "Unknown guard App"),
    ],
)
def test_rules_fail_closed(tmp_path: Path, fixtures, title: str):
    code, out, _ = run_rules(tmp_path, fixtures)
    assert code != 0, out
    assert title in out


@requires_jq
@pytest.mark.parametrize(
    "pages",
    [
        Pages([rules_fixtures()[RULES_ENDPOINT], None]),
        Pages([None, rules_fixtures()[RULES_ENDPOINT]]),
        Pages([rules_fixtures()[RULES_ENDPOINT], {"rules": []}]),
        "",
    ],
    ids=["null-last", "null-first", "object-page", "no-pages"],
)
def test_rules_fail_closed_on_a_bad_page(tmp_path: Path, pages):
    """Codex F: a null, non-array or missing page must not be dropped."""
    code, out, _ = run_rules(tmp_path, {**rules_fixtures(), RULES_ENDPOINT: pages})
    assert code != 0, out
    assert "title=Cannot parse branch rules" in out


@requires_jq
@pytest.mark.parametrize(
    ("over", "title"),
    [
        ({"GUARD_APP_SLUG": ""}, "Unknown guard App"),
        ({"GUARD_APP_SLUG": "other-app"}, "Unknown guard App"),
        ({"APPROVER_APP_ID": ""}, "Oracle guard misconfigured"),
        ({"APPROVER_APP_ID": SLUG}, "Oracle guard misconfigured"),
        ({"BASE_REF": ""}, "Oracle guard misconfigured"),
    ],
)
def test_rules_fail_closed_on_configuration(tmp_path: Path, over, title: str):
    code, out, _ = run_rules(tmp_path, rules_fixtures(), **over)
    assert code != 0, out
    assert title in out


@requires_jq
def test_rules_fail_closed_when_ruleset_is_unreadable(tmp_path: Path):
    fixtures = rules_fixtures()
    del fixtures["repos/o/r/rulesets/7"]
    code, out, _ = run_rules(tmp_path, fixtures)
    assert code != 0
    assert "title=Cannot read ruleset" in out


@requires_jq
@pytest.mark.parametrize(
    "override",
    [{"APP_MODE": "false", "GH_TOKEN": ""}, {"APP_MODE": "true", "GH_TOKEN": ""}],
)
def test_rules_require_the_app_token(tmp_path: Path, override):
    code, out, _ = run_rules(tmp_path, rules_fixtures(), **override)
    assert code != 0
    assert "title=Guard App token missing" in out
    assert not gh_calls(tmp_path), "API called anyway"


@requires_jq
def test_rules_harness_observes_an_injected_early_exit(tmp_path: Path):
    script = step(RULES_STEP)["run"]
    mutated = script.replace("set -euo pipefail\n", "set -euo pipefail\nexit 0\n", 1)
    bad = rules_fixtures(bypass=({"actor_type": "OrganizationAdmin", "actor_id": 1},))
    assert run_rules(tmp_path / "a", bad)[0] != 0
    assert run_rules(tmp_path / "b", bad, mutated)[0] == 0
