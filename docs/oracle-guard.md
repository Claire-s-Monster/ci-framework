# Oracle Guard

This page is the single source of truth for the oracle-catalogue adoption
standard (#521). Other documents and skills link here and don't restate it.

An oracle catalogue keeps acceptance-test expected values in
`tests/acceptance/oracle/`. The values come from an oracle that is independent
of the implementer: stored doc copies with a sha256 and an exact quote,
script-recorded data, property rows, and owner decision rows. A separate agent
writes the rows, and the implementer must not edit them. The standard below
makes "must not edit" enforceable, not advisory.

It has four parts. Each one covers a gap the others leave open:

1. `reusable-oracle-guard.yml`, run from a ref the pull request cannot change.
2. A dedicated GitHub App that posts the approval check-runs.
3. A branch ruleset that requires code-owner review, with no bypass actors.
4. CODEOWNERS entries for every file that configures the gate.

## Threat model: why `pull_request` alone is not enough

The attacker is the author of the pull request, whether a person or an
implementer agent. The goal is to change oracle rows and still get a green
merge.

- **The PR controls its own verifier.** With `on: pull_request`, GitHub runs
  the workflow file from the PR's merge ref, so the PR can edit the job, repoint
  the `uses:` ref, or delete the workflow. A pinned reusable workflow doesn't
  help, because the caller stub that pins it is part of the PR.
- **A checksum is not a gate.** The PR can regenerate `MANIFEST.sha256` along
  with the rows. The hash check catches accidents, not attacks.
- **Self-written approvals can be forged.** Anything a workflow can write
  (commit statuses, github-actions check-runs, labels, marker files in the
  tree) can be written by a rewritten workflow too.
- **Branch protection can't be seen from the repo.** Whether code-owner
  review is required, and who can bypass it, lives in repository settings. A
  repo can look protected and not be.

The guard therefore runs from outside the PR (an org ruleset, or
`pull_request_target`, which GitHub reads from the base branch). It takes
approval only from sources no workflow can write: the approver App's
check-runs and GitHub review history (enforced by the ruleset). And it reads the
ruleset back through the API and fails closed when it can't prove the
settings.

## Lessons from the T1 trial (roth_planner)

These are carried into the standard as hard rules:

1. **The PR could rewrite its own workflow.** The workflow ran from the PR's
   merge ref. The gate code and checksum script were checked out from the base,
   but the PR could still rewrite the jobs and pass. Fix: an org ruleset
   required workflow, or the `pull_request_target` fallback.
2. **The approval record could be forged.** The "approved SHA" was a commit
   status that the workflow wrote itself, so a rewritten workflow could forge
   it. Fix: approval comes only from a check-run whose `app.slug` is the
   dedicated App, or from review history. Statuses, labels, marker files and
   `github-actions` check-runs never count.
3. **Gate config sat outside the guarded set.** A config file steered the gate
   but was not protected. Fix: every file that configures the gate (the caller
   workflow, the manifest, the oracle path and CODEOWNERS itself) is under
   CODEOWNERS.

What T1 got right is kept: CODEOWNERS covered tests, the manifest, scripts,
workflows, `pixi.toml`, config and itself, and the check used the merge base.

The shared gap between both trials was that neither repo had a verified
ruleset. That is why the guard re-reads the rules on every oracle change.

## What the workflow checks

`reusable-oracle-guard.yml` has a single job, `Oracle Guard`. It:

1. Accepts only `pull_request`, `pull_request_target` and `merge_group`.
2. Checks out the head with `fetch-depth: 0` and `persist-credentials: false`,
   confirms the checkout is the event's head SHA, and diffs against
   `git merge-base BASE HEAD`.
3. **Early exit.** If nothing under `oracle-path` changed and the manifest
   didn't change either, it exits 0. The job still runs and reports success,
   so the required check is never skipped or left pending.
4. Fails if oracle files changed but `manifest-path` didn't.
5. Verifies the manifest: every file under `oracle-path` (except the manifest)
   has exactly one entry, every entry exists, every hash matches, and only
   regular files are allowed (no symlinks or submodules). Hashes are taken from
   git objects, so nothing in the worktree is read or run.
6. Requires a check-run with conclusion `success` on the head SHA for each
   name in `required-check-names`, posted by the App named in
   `approver-app-slug`. The latest run per name counts. `github-actions` is
   rejected as an approver. An empty slug fails closed.
7. Verifies the branch rules (see the rules-API check below).

Steps 6 and 7 run even when step 5 fails, so one run reports every problem.

It never executes code from the PR. There are no repository scripts, no
`tools/manifest.py`, and no package installs. The job has `contents: read` and
`checks: read`, and it uses one optional secret pair.

### Inputs

| Input | Default | Notes |
|---|---|---|
| `oracle-path` | `tests/acceptance/oracle/` | Directory of the catalogue. |
| `manifest-path` | `tests/acceptance/oracle/MANIFEST.sha256` | `sha256sum` format; paths are repository-relative and must sit under `oracle-path`. |
| `required-check-names` | `oracle-audit,cross-model-review` | Comma-separated check-run names the App posts. |
| `approver-app-slug` | empty | **Required.** Empty fails closed when the oracle changes. |

The optional App credentials are passed as `ORACLE_GUARD_APP_CLIENT_ID` and
`ORACLE_GUARD_APP_PRIVATE_KEY` (see the rules-API check).

When an org ruleset runs the file directly, inputs aren't available. It then
reads the `ORACLE_GUARD_ORACLE_PATH`, `ORACLE_GUARD_MANIFEST_PATH`,
`ORACLE_GUARD_REQUIRED_CHECKS` and `ORACLE_GUARD_APPROVER_APP_SLUG` variables
(set them at org level), then falls back to the defaults. Repository variables
override org variables, so a repository admin can change them. If repository
admins are outside your trust boundary, point the ruleset at a small workflow in
a central repo that calls `reusable-oracle-guard.yml` at a pinned SHA with
literal inputs.

The manifest is a `sha256sum`-format listing of the **staged blobs**, run from
the repository root after `git add`-ing the oracle files:

```bash
git ls-files -z tests/acceptance/oracle/ \
  | grep -zv '^tests/acceptance/oracle/MANIFEST.sha256$' \
  | while IFS= read -r -d '' f; do
      printf '%s  %s\n' "$(git cat-file blob ":$f" | sha256sum | cut -d' ' -f1)" "$f"
    done > tests/acceptance/oracle/MANIFEST.sha256
```

The guard hashes committed git blobs, so the manifest must too. Hashing the
checkout instead (`xargs -0 sha256sum`) breaks under CRLF conversion or any
smudge filter. Oracle file names must not contain a newline.

## Setup

### 1. Enforcement: org ruleset (preferred)

Create an **organization ruleset** that targets the adopting repositories and
their default and release branches. Add the rule **Require workflows to pass
before merging**, pointing at
`Claire-s-Monster/ci-framework/.github/workflows/reusable-oracle-guard.yml`
pinned to a release tag or full commit SHA, never a branch.

**Plan availability is unconfirmed.** Org rulesets with required workflows
depend on the GitHub plan. The org owner must confirm that the plan supports
them before relying on this path. Until that is confirmed, use the fallback.

If the repos use a merge queue, the required workflow also runs on
`merge_group`. The approver App must then post its check-runs on the merge
group's head SHA as well (see the open points below).

### 1b. Enforcement: caller stub (fallback)

Where org required workflows aren't available, copy
`templates/github/workflows/oracle-guard-caller-template.yml` to
`.github/workflows/oracle-guard.yml`. It triggers on `pull_request_target`
(read from the base branch) and `merge_group`. Then add its check,
`oracle-guard / Oracle Guard`, as a required status check in the ruleset below.

Never change the stub to `pull_request`, never add `paths:`, and never add a
step that runs code from the checkout. `pull_request_target` has access to
secrets, which is safe only because nothing from the PR is executed.

### 2. The approver GitHub App

Create a dedicated GitHub App, owned by the org, for the oracle auditor and the
cross-model reviewer. Their check-runs are the approval record.

- **Repository permissions:** Checks: read and write. Metadata: read. Nothing
  else.
- **Install it** only on repositories that adopt the standard.
- The auditor posts `oracle-audit` and the cross-model reviewer posts
  `cross-model-review` (or whatever names you set in `required-check-names`) on
  the PR head SHA, with conclusion `success` only after the review passes. The
  audit and review markdown stays as human-readable evidence only. It does not
  gate anything.
- Keep the private key out of the adopting repositories. Only the
  auditor/reviewer tooling holds it.
- The guard does not re-trigger when the App posts its check-runs. If the guard
  ran first, re-run its failed job once both check-runs are `success`.

**Bypass-actor reader.** The rules-API check needs a token that can see
ruleset bypass actors. `github.token` never can. Provide a GitHub App with
**Administration: read**, plus **Organization administration: read** for org
rulesets, as the secrets `ORACLE_GUARD_APP_CLIENT_ID` and
`ORACLE_GUARD_APP_PRIVATE_KEY`. A separate read-only App is the least-privilege
choice. Without it, every PR that changes the oracle fails with "Cannot verify
bypass actors". That is intended: the check fails closed instead of passing
silently.

The minted token requests only Administration: read, plus Organization
administration: read when the repository is org-owned. So on an org-owned
repository the App must hold that permission even if every ruleset is a
repository ruleset, or token minting fails (closed). Every step that sees the
secrets or the token runs in `runner.temp`, outside the PR checkout.

### 3. Ruleset settings (no bypass actors)

On the default branch (and any release branch), a ruleset must contain:

- **Require a pull request before merging**, with:
  - Require review from Code Owners (`require_code_owner_review`)
  - Require approval of the most recent reviewable push
    (`require_last_push_approval`)
  - Dismiss stale pull request approvals when new commits are pushed
    (`dismiss_stale_reviews_on_push`)
- **Require status checks to pass**, listing `oracle-audit` and
  `cross-model-review` with the source set to the approver App (not "any
  source"), plus the fallback stub's check if you use it.
- **Bypass list: empty.** No roles, teams, apps or deploy keys. A bypass actor
  turns every rule above into a suggestion.

Use rulesets, not classic branch protection. Classic protection needs admin to
read, so the guard can't verify it.

### 4. CODEOWNERS

Every file that configures the gate is owned by the oracle owners:

```text
# Oracle catalogue: rows, manifest and the guard that protects them (#521)
/tests/acceptance/oracle/                  @your-org/oracle-owners
/tests/acceptance/oracle/MANIFEST.sha256   @your-org/oracle-owners
/.github/workflows/oracle-guard.yml        @your-org/oracle-owners
/.github/CODEOWNERS                        @your-org/oracle-owners
```

Also add any scripts or config that produce oracle rows or steer the guard
(T1 lesson 3). You can validate the syntax with
`GET /repos/{owner}/{repo}/codeowners/errors`.

## The rules-API check (fail closed)

On every PR that changes the oracle, the guard calls
`GET /repos/{owner}/{repo}/rules/branches/{base}` and passes only if:

- a `pull_request` rule has `require_code_owner_review`,
  `require_last_push_approval` and `dismiss_stale_reviews_on_push` all `true`;
- each required check name appears in a `required_status_checks` rule with
  `integration_id` equal to the approver App's ID (`GET /apps/{slug}`);
- the ruleset supplying each of those rules has `enforcement: active` and an
  **empty** `bypass_actors` list (`GET /repos/{o}/{r}/rulesets/{id}` or
  `GET /orgs/{org}/rulesets/{id}`). The rules endpoint documents that it omits
  `evaluate` and `disabled` rulesets, but its response has no enforcement
  field, so the guard checks each ruleset itself.

Any API error, unknown ruleset source, or a ruleset response without a visible
`bypass_actors` array fails the job. There is no `github.token` fallback for
this step: without the App secrets it fails with a message naming the missing
permission.

## The skipped-check trap

Branch protection counts a **skipped** job as passing. A workflow that **never
triggers** leaves its required check pending forever. Both break a gate, in
opposite directions. So:

- There is no `on.paths` filter, in either the reusable workflow or the stub.
- There is no job-level `if:` on the gating job, and no `needs:` on a job that
  could be skipped.
- The job always runs. When the oracle is untouched it exits 0 early. The later
  steps are skipped at step level, which doesn't change the job's conclusion.

`framework/tests/workflows/test_oracle_guard.py` asserts all three.

## Self-test in ci-framework

The reusable workflow also triggers on `pull_request` and `merge_group`, so
every ci-framework PR runs it. ci-framework has no oracle directory, so each
run exercises the early-exit path. The changed-oracle paths run in the test
suite, which executes the workflow's own scripts against temporary git
repositories with a stubbed `gh`.

## Open points

- Whether the org's GitHub plan offers org rulesets with required workflows
  (owner to confirm).
- With a merge queue, the approver App must re-post its check-runs on the merge
  group head SHA, because the guard checks the SHA it runs on.
- Org-required workflows on fork PRs may not receive secrets. In that case a
  fork PR that changes the oracle fails closed at the rules check.
