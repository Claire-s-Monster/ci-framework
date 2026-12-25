# Oracle Guard

This page is the single source of truth for the oracle-catalogue adoption
standard (#521). Other documents and skills link here and don't restate it.

An oracle catalogue keeps acceptance-test expected values in
`tests/acceptance/oracle/`. The values come from an oracle that is independent
of the implementer: stored doc copies with a sha256 and an exact quote,
script-recorded data, property rows, and owner decision rows. A separate agent
writes the rows, and the implementer must not edit them. The standard below
makes "must not edit" enforceable, not advisory.

It has five parts. Each one covers a gap the others leave open:

1. `reusable-oracle-guard.yml`, run from a ref the pull request cannot change.
2. A dedicated **approver** GitHub App that posts the approval check-runs. Its
   key lives only with the auditor and reviewer tooling. The repository owner,
   not the App, attests the ruleset has no bypass actors.
3. A separate, read-only **guard** GitHub App that lets the workflow read the
   branch rules and each ruleset's enforcement.
4. A repository ruleset that requires code-owner review, with no bypass actors.
5. CODEOWNERS entries for every file that configures the gate.

## Threat model: why `pull_request` alone is not enough

The attacker is the author of the pull request, whether a person or an
implementer agent, and may have write access to the repository. The goal is to
change oracle rows and still get a green merge.

- **The PR controls its own verifier.** With `on: pull_request`, GitHub runs
  the workflow file from the PR's merge ref, so the PR can edit the job, repoint
  the `uses:` ref, or delete the workflow. A pinned reusable workflow doesn't
  help, because the caller stub that pins it is part of the PR. The same holds
  for a stub's `merge_group` trigger: the queued PR's own copy runs.
- **A checksum is not a gate.** The PR can regenerate `MANIFEST.sha256` along
  with the rows. The hash check catches accidents, not attacks.
- **Self-written approvals can be forged.** Anything a workflow can write
  (commit statuses, github-actions check-runs, labels, marker files in the
  tree) can be written by a rewritten workflow too. A check name alone proves
  nothing either: any workflow or App can report a check with that name.
- **Actions secrets are readable by the PR author.** A same-repository PR
  author with write access can add a `pull_request` workflow that reads any
  repository or org Actions secret the repo can use. So a key stored as an
  Actions secret must be assumed to be in the attacker's hands. If the approver
  App's key were stored that way, the PR could post its own approval
  check-runs. That is why the approver App and the guard App are separate, and
  why the approver key must **never be stored as an Actions secret** on the
  adopting repository or its org.
- **An App slug is mutable.** Apps can be renamed and slugs reused, so the
  guard matches approvals on the numeric App ID, never the slug.
- **Branch protection can't be seen from the repo.** Whether code-owner
  review is required, and who can bypass it, lives in repository settings. A
  repo can look protected and not be.
- **Bypass actors are hidden from read-only tokens.** GitHub returns a
  ruleset's `bypass_actors` only to callers with write access to the ruleset
  ([Get a repository ruleset](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset)).
  Neither the guard nor the approver can see them with Administration: read.
  A live probe confirmed it: an Administration: read App token got the ruleset
  with the field omitted (MementoRC/hb-market-connector Actions run
  47908008132). The repository owner attests that the list is empty.
- **File names are attacker-controlled.** A path with a newline could inject a
  workflow command into the log. Every path the guard prints has control
  characters replaced with `?` and `%` escaped, so each diagnostic stays one
  line.

The guard therefore runs from outside the PR (an org ruleset, or
`pull_request_target`, which GitHub reads from the base branch). It takes
approval only from sources no workflow can write: the approver App's
check-runs (matched by App ID and the exact candidate SHA) and GitHub review
history (enforced by the ruleset). And it reads the ruleset back through the
API and fails closed when it can't prove the settings it can see. Bypass
actors are the one setting nobody verifies: the repository owner attests them.

Org required workflows are not available for public repositories, so there the
`pull_request_target` caller stub is the enforcement path, and the only one. The
caller never checks out or runs PR code. It needs a repository Actions event
policy (see "Allow pull_request_target (public repos)"). Where an org has
required workflows (private and internal repositories), they remain an option
and are the only mode a pull request cannot tamper with. The stub rests on
code-owner review of the stub, because anyone who can merge a change to the
stub can disable the guard for later pull requests.

## Lessons from the T1 trial (roth_planner)

These are carried into the standard as hard rules:

1. **The PR could rewrite its own workflow.** The workflow ran from the PR's
   merge ref. The gate code and checksum script were checked out from the base,
   but the PR could still rewrite the jobs and pass. Fix: an org ruleset
   required workflow (where available), or the `pull_request_target` caller
   stub.
2. **The approval record could be forged.** The "approved SHA" was a commit
   status that the workflow wrote itself, so a rewritten workflow could forge
   it. Fix: approval comes only from a check-run whose numeric `app.id` is the
   dedicated approver App and whose `head_sha` is the candidate SHA, or from
   review history. Statuses, labels, marker files, slugs and `github-actions`
   check-runs never count.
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
2. Checks out only the trusted **base** commit, with `fetch-depth: 0` and
   `persist-credentials: false`. The PR is never checked out. Instead it
   fetches git objects into `refs/oracle-guard/*`: for a pull request,
   `refs/pull/N/head` and GitHub's test merge `refs/pull/N/merge`; for a merge
   group, the merge-group head. Fetching skips submodules and tags, and the
   token is passed for that one command only. This also keeps fork PRs working
   under `pull_request_target`, where a checkout of the fork head may be
   refused.
3. Confirms the fetched head is the event's head SHA, and that the merge
   candidate is a merge of exactly that head (a stale `refs/pull/N/merge`
   fails; re-run the job). A missing merge ref, for example on a conflicted
   PR, fails closed.
4. Computes the scope as the union of two diffs, both with
   `--ignore-submodules=none` so a `.gitmodules` `ignore` setting cannot hide a
   gitlink change:
   - the PR head against `git merge-base BASE HEAD`;
   - the exact candidate against its exact base: `refs/pull/N/merge` against
     its first parent, or the merge-group head against `base_sha`. This
     catches oracle changes that exist only in the merge result, for example a
     base-side rename into the oracle combined with a PR-side edit.
5. **Early exit.** If nothing under `oracle-path` changed and the manifest
   didn't change either, the scope step reports `changed=false`. The job still
   runs and reports success, so the required check is never skipped or left
   pending. A separate step fails the job unless the scope step reported
   exactly `changed=true` or `changed=false`.
6. Fails if oracle files changed but `manifest-path` didn't.
7. Verifies the manifest on the merge candidate (the tree that would land):
   every file under `oracle-path` (except the manifest) has exactly one entry,
   every entry exists, every hash matches, and only regular files are allowed
   (no symlinks or submodules). Hashes are taken from git objects, so nothing
   in the worktree is read or run.
8. Requires a check-run with conclusion `success` for each name in
   `required-check-names`, whose `app.id` equals `approver-app-id` and whose
   `head_sha` equals the candidate SHA: the PR head SHA, or on `merge_group` the
   merge-group head SHA. The latest run per name counts. `github-actions` (App
   ID 15368) is rejected as an approver. An empty or non-numeric ID fails
   closed.
9. Verifies the branch rules (see the rules-API check below).

Steps 8 and 9 run even when step 7 fails, so one run reports every problem.

It never executes code from the PR. There are no repository scripts, no
`tools/manifest.py`, and no package installs. The job has `contents: read` and
`checks: read`, and it uses one optional secret pair: the guard App's.

### Remaining limits of the scope check

- `refs/pull/N/merge` is GitHub's merge of the head into the base tip at the
  time it was computed. If the base moves after the run, the merge that
  actually lands can differ. Use a merge queue (with the org required-workflow
  mode) to check the exact commit that lands; otherwise rely on "require
  branches to be up to date" in the ruleset.
- The merge commit is computed by GitHub, not by the PR, but its content comes
  from both sides. The guard trusts GitHub's merge, not the PR author.
- `git ls-tree` has no submodule-ignore setting: it lists gitlinks as mode
  160000, which the manifest check rejects.

### Inputs

| Input | Default | Notes |
|---|---|---|
| `oracle-path` | `tests/acceptance/oracle/` | Directory of the catalogue. |
| `manifest-path` | `tests/acceptance/oracle/MANIFEST.sha256` | `sha256sum` format; paths are repository-relative and must sit under `oracle-path`. |
| `required-check-names` | `oracle-audit,cross-model-review` | Comma-separated check-run names the approver App posts. |
| `approver-app-id` | empty | **Required.** The approver App's numeric App ID (shown on the App's settings page, or `GET /apps/{slug}` `.id`). Not the slug. Empty fails closed when the oracle changes. |
| `secrets-environment` | empty | Optional. Name of a deployment environment the job runs in, so environment-scoped `ORACLE_GUARD_RULES_*` secrets resolve. Empty means no environment. See "Environment-scoped secrets". |

The only secrets are the guard App's: `ORACLE_GUARD_RULES_APP_CLIENT_ID` and
`ORACLE_GUARD_RULES_APP_PRIVATE_KEY` (see the rules-API check).

When an org ruleset runs the file directly, inputs aren't available. It then
reads the `ORACLE_GUARD_ORACLE_PATH`, `ORACLE_GUARD_MANIFEST_PATH`,
`ORACLE_GUARD_REQUIRED_CHECKS` and `ORACLE_GUARD_APPROVER_APP_ID` variables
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

#### Manifest format accepted by the guard

Each line is `<sha256>` plus two spaces (or a space and `*`) plus the path. The
hash is lowercase hex. Line order does not matter, the final newline is
optional, CR is stripped and blank lines are skipped. A duplicate path is
rejected. Paths are repository-relative, start with the oracle path exactly,
and are not normalised, so `./tests/...` fails.

Every committed file under the oracle path except the manifest must be listed
and must be a regular file (mode 100644 or 100755). Gitlinks and symlinks are
rejected, and so is an entry with no matching file. Hashes come from the
committed blobs on the merge candidate (`git cat-file blob`, not `sha256sum -c`),
so generate the manifest from staged or committed content, as the recipe does.

A generator such as market-connector's `tests/acceptance/oracle/tools/manifest.py`
writes a compatible manifest. It skips gitlinks silently, while the guard rejects
any non-regular file under the oracle path. Keep submodules out of the oracle
directory; the mismatch fails closed, not open.

## Setup

### 1. Enforcement: org ruleset (private and internal repositories)

Org rulesets with required workflows are not available for public repositories.
Public repositories use the caller stub in section 1b.

For a private or internal repository, create an **organization ruleset** that
targets the adopting repositories and their default and release branches. Add
the rule **Require workflows to pass before merging**, pointing at
`Claire-s-Monster/ci-framework/.github/workflows/reusable-oracle-guard.yml`
pinned to a release tag or full commit SHA, never a branch. This is the only
mode a pull request cannot tamper with: the workflow file comes from
ci-framework, not from the PR or its base branch.

**Plan availability is unconfirmed.** Org rulesets with required workflows
depend on the GitHub plan. The org owner must confirm that the plan supports
them before relying on this path. Until that is confirmed, use the caller stub
(section 1b).

If the repos use a merge queue, the required workflow also runs on
`merge_group`. The approver App must then post its check-runs on the merge
group's head SHA as well (see the open points below).

Note that the org ruleset that *runs* the workflow is fine at org level. The
rules the guard *verifies* (code-owner review and the pinned approval checks,
section 4) must sit in a repository ruleset; see the rules-API check.

### 1b. Enforcement: caller stub (public repositories)

This is the enforcement path for public repositories, where org required
workflows aren't available. It also works anywhere else they aren't. Copy
`templates/github/workflows/oracle-guard-caller-template.yml` to
`.github/workflows/oracle-guard.yml`. It triggers on `pull_request_target`
only (read from the base branch). Then add its check,
`oracle-guard / Oracle Guard`, as a required status check in the ruleset below.

This mode rests on code-owner review of the stub: anyone who can merge a change
to the stub can disable the guard for later pull requests, and a required check
name can be reported by any workflow. Keep the stub under CODEOWNERS with no
bypass. Because a workflow added by a pull request can report the same check
name (pinning the check to the GitHub Actions app does not stop this, as that
workflow also runs as Actions), put the whole `/.github/workflows/` directory
under CODEOWNERS, not just the stub.

The stub deliberately has no `merge_group` trigger: on `merge_group` GitHub
runs the copy of the stub inside the queued pull request, which that pull
request can edit. With a merge queue, use the org ruleset mode (private and
internal repositories only).

Never change the stub to `pull_request`, never add `paths:` or `merge_group`,
and never add a step that runs code from the checkout. `pull_request_target`
has access to secrets, which is safe only because nothing from the PR is
checked out or executed.

#### Allow `pull_request_target` (public repos)

Since 2026-12-02, GitHub blocks `pull_request_target` in public repositories
that have no explicit Actions event policy
([default policy](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)).
A blocked run ends in `startup_failure` after 0s with no jobs. The run
annotation reads: "GitHub restricts `pull_request_target` on public
repositories by default. To allow the event trigger, configure an Actions
policy." Private and internal repositories are unaffected, and an existing
applicable event policy is not replaced.

Each adopting public repository adds a repository-level **Restrict events**
workflow-execution policy that allows `pull_request_target` for the oracle
guard workflow only:

- **UI:** repository Settings > Actions (left sidebar) > Policies. Create a
  policy with a Restrict events protection, target the workflow
  `.github/workflows/oracle-guard.yml`, and set enforcement to Active.
- **REST** (see [Actions policies](https://docs.github.com/en/rest/actions/policies)
  and [controlling workflow execution](https://docs.github.com/en/actions/how-tos/administer/control-workflow-execution)):
  `POST /repos/{owner}/{repo}/actions/policies` (org equivalent
  `POST /orgs/{org}/actions/policies`), with headers
  `Accept: application/vnd.github+json`, `X-GitHub-Api-Version: 2026-03-10`,
  `Content-Type: application/json` and a Bearer token. Also `GET` on the same path, and `GET`, `PUT` and
  `DELETE /repos/{owner}/{repo}/actions/policies/{policy_id}`. Body:

  ```json
  {
    "name": "Allow pull_request_target for oracle-guard",
    "enforcement": "active",
    "conditions": {
      "workflow_path": {
        "include": [".github/workflows/oracle-guard.yml"],
        "exclude": []
      }
    },
    "rules": [
      {
        "type": "restrict_action_events",
        "parameters": {
          "allowed_events": ["pull_request_target"]
        }
      }
    ]
  }
  ```

  `allowed_events` is an allow-list for the workflows the policy matches: events
  not listed are blocked for them. List every event the file triggers on; the
  template has one trigger, `pull_request_target`.

Scope it to that one workflow path, not all workflows (`~ALL`). Allowing
`pull_request_target` everywhere widens the attack surface for every other
workflow in the repository. Schema points (API version 2026-03-10):

- Set enforcement to `active`. `evaluate` only reports what would happen and
  does not lift the default block, so a trial in `evaluate` mode still ends in
  `startup_failure`. Scope the policy with `conditions.workflow_path` (include
  and exclude globs) to `.github/workflows/oracle-guard.yml`.
- If you add another trigger to the stub (for example `workflow_dispatch`),
  add it to `allowed_events` too.
- Repository-level `conditions` accept only `workflow_path`, with both
  `include` and `exclude` arrays required (use an empty `exclude`). `~ALL`
  must appear alone in `include`.
- Update a policy with `PUT .../actions/policies/{policy_id}` (integer id).
  Listing returns `{total_count, policies}`.

To confirm, re-run the caller workflow on a pull request. It must not end in
`startup_failure`; it should start and report `oracle-guard / Oracle Guard`.

Not yet verified:

- The token permission the policies endpoint needs is not documented. Repo
  admin is the likely requirement, untested.
- Whether `workflow_path` matches the caller file only or also the called
  reusable workflow.
- The body above is assembled from the documented schema, not copied from a
  doc example.

These will be confirmed when the first adopter (roth_planner) creates the
policy and re-runs the caller.

### 2. The approver GitHub App

Create a dedicated GitHub App, owned by the org, for the oracle auditor and the
cross-model reviewer. Their check-runs are the approval record.

- **Repository permissions:** Administration: read and Checks: write.
  Metadata: read. Nothing else. Administration: write is deliberately not
  granted (owner decision, 2026-12-07), so the approver cannot see
  `bypass_actors`, which GitHub returns only with write access to the ruleset
  ([docs](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset)).
- **Install it** only on repositories that adopt the standard.
- The auditor posts `oracle-audit` and the cross-model reviewer posts
  `cross-model-review` (or whatever names you set in `required-check-names`) on
  the PR head SHA, with conclusion `success` only after the review passes. The
  audit and review markdown stays as human-readable evidence only. It does not
  gate anything.
- Pass its **numeric App ID** as `approver-app-id` (or the
  `ORACLE_GUARD_APPROVER_APP_ID` variable). The ID is public and not a secret.
- **Hard requirement:** the approver App's private key must never be stored as
  an Actions secret on the adopting repository or its org (nor as a Dependabot
  or environment secret any workflow there can read). Only the external auditor
  and reviewer tooling holds it. Anyone who can read the key can post approval
  check-runs.
- The guard does not re-trigger when the App posts its check-runs. If the guard
  ran first, re-run its failed job once both check-runs are `success`. See
  "Re-running the guard after the checks land" below.

#### Coverage: post both checks on every PR

Once the approver App's checks are pinned as required in the ruleset (section
4), the approver tooling must post **both** checks (every name in
`required-check-names`, by default `oracle-audit` and `cross-model-review`) on
**every** PR to the protected branch, not only on oracle-changing ones.
Ruleset required status checks apply to every PR targeting the branch. GitHub's
ruleset documentation offers no path or file-pattern condition for them (file
patterns exist only for the required-reviewers and restrict-file-paths rules; see
[Available rules for rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets)).
A PR that touches no
oracle path, such as a Dependabot bump, would otherwise block forever on a
pinned check nobody posts. The guard itself ends green on such a PR (see "What
the workflow checks", step 5), but that doesn't satisfy the pinned approver
checks.

Suggested convention for a PR that changes no oracle path: decide that from the
trusted base (the same scope the guard computes, never from the PR's own
workflow files), and post each check with conclusion `success` and the summary
`not applicable: no oracle paths changed`. This is mechanical and can't approve
an oracle change: the pins above still require the real approver checks, from
the approver App, on every PR that does change the oracle.

A `not applicable` success is only valid for the scope it was computed against.
The guard doesn't read the summary: it accepts any `success` at the candidate
head SHA. If the base branch moves, or the merge candidate otherwise changes so
that it now includes oracle paths, while the PR head SHA stays the same, an
earlier `not applicable` success would still satisfy the guard. The poster must
recompute the scope against the current base whenever the base changes, and for
a PR that now touches the oracle must post a non-success check (a later run
with the same name overrides the earlier success) until a real audit passes.

What the guard reads from a check-run is only `name`, `app.id`, `head_sha` and
`conclusion`. It does not read `output` or `details_url`, so the summary is for
humans only. Per name, the latest run (highest id) must be `success`
(`sort_by(.id) | last` in `.github/workflows/reusable-oracle-guard.yml`): a
later non-success run with the same name overrides an earlier success. Any push
changes the head SHA, so both checks must be posted again at the new head.

#### Who posts the checks

The standard doesn't say whether the poster is a person or automation. Either
way, the implementing agent that wrote the change must not be able to post a
`success` on its own. For example, gate the poster on the code owner's
`APPROVED` review at the current head SHA, and have it hold the approver key
outside anything the implementer can run (see the hard requirement above).

#### Re-running the guard after the checks land

The guard doesn't re-run when the checks are posted, so the run that finished
before them stays failed. Whoever operates the approver tooling (or the repo
owner, by hand) re-runs the failed `oracle-guard / Oracle Guard` job after both
checks are `success` at the head SHA, from the PR's Checks tab, `gh run rerun
<run-id> --failed`, or `POST /repos/{o}/{r}/actions/runs/{run_id}/rerun-failed-jobs`.
That needs the **Actions: write** permission (repository write access for a
person, or Actions: write on a token or App). The approver App as specified
here has no Actions permission, so it can't do this itself: grant it
deliberately or leave the re-run to a person. Don't give the guard App write
access for this.

#### Approver obligations

The external tooling holding the approver key MUST, before posting any
`success` check-run:

- [ ] List every rule that applies to the base branch
      (`GET /repos/{o}/{r}/rules/branches/{base}`).
- [ ] Read each ruleset behind them (`GET /repos/{o}/{r}/rulesets/{id}`, and
      the org endpoint for org rulesets) with the approver App's
      Administration: read token, because the rules endpoint does not return
      `enforcement`.
- [ ] Refuse to approve if any of those rulesets has `enforcement` other than
      `active`.
- [ ] Post the check-run with `head_sha` set to the exact candidate SHA, and
      only after the checks above passed for that SHA.

A `success` check-run from the approver App attests the rules and enforcement
it read at that SHA. It is NOT evidence about bypass actors. Tooling that
skips these steps silently removes that protection.

#### Owner obligations

The repository owner holds the bypass-list duty, because no App in this design
can read it:

- [ ] Keep every ruleset that applies to the protected branches with an empty
      bypass list.
- [ ] Check it in Settings > Rules > Rulesets after any ruleset change (the UI
      shows the list to admins). For org rulesets the same check is made at org
      level by an organization admin.

No App can verify this with the permissions this design grants. It is
residual trust that the guard does not verify.

### 3. The guard GitHub App (read-only)

The rules-API check reads the branch rules and each ruleset's enforcement with
a guard App token, never `github.token`. Create a **separate** GitHub App, the
guard App:

- **Repository permissions:** Administration: read. Metadata: read. Nothing
  else. In particular no Checks permission, and no organization permissions.
- Store its credentials as the Actions secrets
  `ORACLE_GUARD_RULES_APP_CLIENT_ID` and `ORACLE_GUARD_RULES_APP_PRIVATE_KEY`.
  Assume a PR author can read them; the App must therefore be read-only.
  Giving it write access to see `bypass_actors` would hand a PR author a token
  that can edit or delete the very rulesets the guard checks. That is why the
  bypass list is attested by the repository owner instead.
- It must not be the approver App. The guard looks up the guard App's ID from
  the minted token (`GET /apps/{slug}`) and fails with "Guard App is the
  approver App" if it equals `approver-app-id`.

Without the guard App, every PR that changes the oracle fails with "Guard App
token missing". That is intended: the check fails closed instead of passing
silently.

#### Environment-scoped secrets (recommended for repos where agents open same-repo PRs)

Repository Actions secrets are readable by a `pull_request` workflow that a
same-repository PR adds. An environment whose deployment branches are limited
to the protected base branches is not.

1. Create an environment (for example `oracle-guard`). Limit its deployment
   branches to the protected base branches (`development`, `main`). Add NO
   required reviewers: they would block every PR.
2. Store `ORACLE_GUARD_RULES_APP_CLIENT_ID` and
   `ORACLE_GUARD_RULES_APP_PRIVATE_KEY` in that environment, and pass
   `secrets-environment: oracle-guard` in the caller stub. Under
   `pull_request_target` the run's ref is the base branch, so the
   deployment-branch rule passes; a PR-added workflow cannot enter the
   environment.
3. The environment secret takes precedence over a same-named secret the caller
   passes, but only inside the guard job. Delete any same-named repository or
   organization Actions secrets and drop the caller's `secrets:` mapping for
   them: otherwise a same-repository `pull_request` workflow can still read
   those secrets directly and mint the guard App token.
4. Do not define `ORACLE_GUARD_APPROVER_APP_ID` as an environment variable in
   this environment. The job runs in the environment, so an environment
   variable of that name would override the repository variable and change
   which App the approver checks accept. Set the approver ID through the
   repository variable or the `approver-app-id` input only.
5. Each run adds a deployment entry to the PR.
6. The org "Require workflows" ruleset mode runs on the PR merge ref, which a
   branch-restricted environment rejects. Leave `secrets-environment` empty in
   that mode.

The approver App's key still never goes in an environment or in any secret
(see "The approver GitHub App").

The minted token requests only Administration: read, scoped to the repository.
Every step that sees the secrets or the token runs in `runner.temp`, outside
the checkout.

### 4. Ruleset settings (no bypass actors)

On the default branch (and any release branch), a **repository** ruleset must
contain:

- **Require a pull request before merging**, with:
  - Require review from Code Owners (`require_code_owner_review`)
  - Require approval of the most recent reviewable push
    (`require_last_push_approval`)
  - Dismiss stale pull request approvals when new commits are pushed
    (`dismiss_stale_reviews_on_push`)
  - Required approvals: at least 1 (`required_approving_review_count`)

  GitHub never counts the PR author's own approval, so a code owner who
  authored a PR cannot satisfy the review. Oracle-path PRs therefore need an
  author other than the sole code owner (for example the CIFrameworkBot
  identity), with the code owner approving. With the count at 0, GitHub let a
  sole-code-owner author merge with zero approvals (#540).
- **Require status checks to pass**, listing `oracle-audit` and
  `cross-model-review` with the source set to the approver App (not "any
  source"), plus the caller stub's check if you use it. These pins apply to
  every PR to the branch, so the approver must post both checks on every PR
  (see "Coverage: post both checks on every PR"). Until approver tooling
  exists, see section 6.
- **Bypass list: empty.** No roles, teams, apps or deploy keys. A bypass actor
  turns every rule above into a suggestion. The repository owner attests this
  (see "Owner obligations"); neither the guard nor the approver can see the
  list.

Use rulesets, not classic branch protection. Classic protection needs admin to
read, so the guard can't verify it. Org rulesets may add the same rules on top,
but the guard does not count them (see below).

### 5. CODEOWNERS

Every file that configures the gate is owned by the oracle owners:

```text
# Oracle catalogue: rows, manifest and the guard that protects them (#521)
/tests/acceptance/oracle/                  @your-org/oracle-owners
/tests/acceptance/oracle/MANIFEST.sha256   @your-org/oracle-owners
/.github/workflows/oracle-guard.yml        @your-org/oracle-owners
/.github/workflows/                        @your-org/oracle-owners
/.github/CODEOWNERS                        @your-org/oracle-owners
```

Also add any scripts or config that produce oracle rows or steer the guard
(T1 lesson 3). You can validate the syntax with
`GET /repos/{owner}/{repo}/codeowners/errors`.

### 6. Rollout order and staging before a poster exists

**Rollout order.** A caller stub added in a PR can't run on that PR:
`pull_request_target` takes the workflow from the base branch, which doesn't
have it yet. So:

1. Merge the caller stub (with its CODEOWNERS lines and, for a public repo, the
   Actions event policy) first. GitHub evaluates required code-owner review
   against the CODEOWNERS file on the **base** branch, so the new ownership
   lines in this bootstrap PR do not protect it. Have a trusted human (the
   repository owner or an existing code owner) review and approve this PR, and
   don't rely on the ruleset's code-owner rule to do it. Merging an unreviewed
   `pull_request_target` stub lets whoever wrote it run with access to Actions
   secrets on later PRs.
2. Open a follow-up PR and check the recorded check context string. For the
   stub it is `oracle-guard / Oracle Guard`; copy it from the PR's checks, not
   from memory.
3. Only then add it as a required status check in the ruleset.

Until step 3 is done the guard can fail without blocking a merge. Keep oracle
changes frozen from the moment the stub merges until the ruleset requires its
check, or an oracle change merged in that interval lands unguarded.

Making it required before it has ever run leaves every PR pending forever.

**Staging before a poster exists.** Between wiring the guard and having
approver tooling that posts `oracle-audit` and `cross-model-review`, require
only `oracle-guard / Oracle Guard`. Don't pin the approver checks yet, because
every PR would then block on checks nobody posts. In this stage oracle changes
stay frozen: the guard fails closed on any PR that changes the oracle, because
the branch-rules step finds no required check pinned to `approver-app-id`. That
is intended.

For a rare oracle PR during staging, the owner can open a manual pin window:

1. The owner adds the pinned approver checks to the ruleset.
2. The owner's tooling runs the approver obligations and posts both checks at
   the head SHA.
3. Re-run the guard (see "Re-running the guard after the checks land").
4. Merge.
5. Remove the pin.

While the pin is in place, every other PR to the branch needs both checks too
(see "Coverage"), so keep the window short. Once a poster covers every PR, keep
the pin permanently.

## The rules-API check (fail closed)

On every PR that changes the oracle, the guard first checks that the guard App
is not the approver App. It then calls
`GET /repos/{owner}/{repo}/rules/branches/{base}` and passes only if:

- the response is one or more pages, each a JSON array (a null or non-array
  page fails instead of being dropped);
- a `pull_request` rule has `require_code_owner_review`,
  `require_last_push_approval` and `dismiss_stale_reviews_on_push` all `true`,
  and `required_approving_review_count` of at least 1 (a missing value counts
  as 0 and fails; #540);
- each required check name appears in a `required_status_checks` rule with
  `integration_id` equal to `approver-app-id`;
- the ruleset supplying each of those rules is a **repository** ruleset with
  `enforcement: active` (`GET /repos/{o}/{r}/rulesets/{id}`). The rules
  endpoint documents that it omits `evaluate` and `disabled` rulesets, but its
  response has no enforcement field, so the guard checks each ruleset itself.

**Bypass actors are attested, not verified, here.** GitHub returns
`bypass_actors` only to callers with write access to the ruleset
([docs](https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset)),
so the read-only guard token normally doesn't see it. The approver App
(Administration: read) doesn't see it either. The guard handles
`bypass_actors` in four cases:

- **Absent or `null`**: accepted as not visible to a read-only token. The
  "no bypass actors" guarantee comes from the repository owner, not from any
  check-run (see "Owner obligations"). The step summary says so on every run.
- **Empty array**: pass.
- **Non-empty array**: fail with "Ruleset has bypass actors".
- **Any other type**: fail with "Cannot parse ruleset" (unparseable).

The `null` case is covered by
`test_rules_pass_when_bypass_actors_are_not_visible[null]`.

**Org rulesets don't count.** GitHub's REST reference lists
Organization administration: write as the fine-grained permission for reading
organization rulesets (`GET /orgs/{org}/rulesets/{id}`). The guard App stays
read-only, so rules supplied by an org ruleset are reported as "Org ruleset
not counted" and ignored. Put the oracle protections in a repository ruleset.

Any API error, unknown ruleset source, or unparseable ruleset fails the job.
There is no `github.token` fallback for this step: without the guard App
secrets it fails with a message naming the missing permission.

## The skipped-check trap

Branch protection counts a **skipped** job as passing. A workflow that **never
triggers** leaves its required check pending forever. Both break a gate, in
opposite directions. So:

- There is no `on.paths` filter, in either the reusable workflow or the stub.
- There is no job-level `if:` on the gating job, and no `needs:` on a job that
  could be skipped.
- The job always runs. When the oracle is untouched the scope step reports
  `changed=false` and the later steps are skipped at step level, which doesn't
  change the job's conclusion. If the scope step reports anything else, or
  nothing, the job fails.

`framework/tests/workflows/test_oracle_guard.py` asserts all of these.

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
  group head SHA, because the guard checks the candidate SHA it runs on.
- Org-required workflows on fork PRs may not receive secrets. In that case a
  fork PR that changes the oracle fails closed at the rules check.
- Resolved (#525): the approver tooling no longer checks bypass actors. The
  repository owner attests the bypass list is empty (see "Owner obligations").
  The approver's rules-list, enforcement and `head_sha` checks live outside
  this repository and must be implemented before adoption; the guard cannot
  detect tooling that skips them.
