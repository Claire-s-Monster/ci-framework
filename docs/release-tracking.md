# Release Tracking

`reusable-release-tracking.yml` tracks an issue from "fixed" to "shipped" with
two labels (#394).

| Label | Meaning |
|-------|---------|
| `fixed-in-development` | A pull request closing the issue merged into the development branch. Not yet in a tagged release. |
| `released` | A release tag contains every fix recorded for the issue. |

## Why

GitHub's `Closes #N` only fires when a pull request merges into the default
branch. With a `development` -> `main` flow, issues stay open (or are closed
with no signal) while the fix sits on `development`, and consumers pin released
tags, not branches. This workflow closes the gap.

## Modes

**Fixed mode** (no `tag` input), run on a merged pull request into the
development branch:

- Finds same-repo issues named by a closing keyword (`close(s|d)`,
  `fix(es|ed)`, `resolve(s|d)`) in the PR title, body and commit messages.
- Adds `fixed-in-development`, posts a comment carrying a hidden marker with
  the merge sha, and closes the issue as completed. Re-runs do not post a
  second comment.
- Re-runs are no-ops once the merge sha's marker is on the issue and it is
  fully tracked: labelled `fixed-in-development` alone, or `released` alone
  with a release comment posted after the marker. A re-run never strips a
  `released` label applied since, and never re-closes an issue someone
  reopened. Any other state is a run that died mid-way and is finished: no
  label, both labels, or a `released` label left from an older release that
  this fix supersedes.

**Released mode** (`tag` input set), run after a release is created:

- Looks at closed issues labelled `fixed-in-development`.
- If every marker sha is contained in the tag (GitHub compare status `ahead`
  or `identical`), comments with a link to the release, then adds `released`
  and removes `fixed-in-development`. Otherwise the issue is left untouched.
  The comment comes first, so a run that fails part-way leaves
  `fixed-in-development` and the next run retries the issue; a retry reuses an
  existing comment for the same tag.

### Concurrent fixed and released runs

A fixed-mode run can post a new marker on an issue while a released-mode run
is processing it (#559). Released mode re-reads the issue's markers right
before it writes labels (changed: the issue is skipped with a notice) and
again right after (changed: the swap is rolled back to `fixed-in-development`
and the release comment is deleted). Fixed mode posts
its marker before writing labels, so whichever way the two runs interleave,
an issue with a newer, unreleased fix ends labelled `fixed-in-development`.
A skipped issue is picked up by the next released-mode run for that tag
(`workflow_dispatch` with `tag`).

There is deliberately no repository-wide `concurrency` group: GitHub keeps one
pending run per group and cancels the pending one when another is queued, so
a shared group would silently drop fixed or released runs. This repo's caller
groups per event, tag and commit only, which de-duplicates re-runs of one
push without letting the daily sweep and tagged dispatches (all on the default
branch's commit) displace each other.

## How this repo wires it

- `.github/workflows/release-tracking.yml` calls fixed mode on `push` to
  `development` and offers a `workflow_dispatch` with a `tag` input to re-run
  released mode. A `resolve` job maps the pushed commit to its merged PR
  (`GET /repos/{owner}/{repo}/commits/{sha}/pulls`, base `development`) and
  passes the number as `pr-number`; with no PR (a direct push) it skips with a
  notice. The association can lag the push, so an empty answer or a failed
  call is retried (5 attempts, 10 s apart) first; a lookup that still fails
  fails the job instead of passing as a direct push. There is no checkout and
  no PR code runs.
- Catch-up sweep (#560): a `schedule` (daily) and a `workflow_dispatch` with
  an empty `tag` run the `sweep` job, which calls the reusable workflow with
  `sweep-days: "7"`. It runs fixed mode for every PR merged into `development`
  in that window. This catches merges the push trigger never saw, most notably
  merges made with `GITHUB_TOKEN` (the Dependabot auto-merge fallback), which
  start no push workflow. Already tracked issues are left alone, so the sweep
  is safe to repeat. It then runs released mode against the latest release
  (`GET /releases/latest`), so a caught-up merge that already shipped ends
  `released`, and a release swap that failed part-way is retried. Scheduled
  runs use the default branch's copy of the
  workflow, so the sweep starts once this file reaches `main`.
- Why `push` and not `pull_request_target`: the earlier trigger only existed to
  get a write token (`issues: write`) on fork and Dependabot PRs, since a plain
  `pull_request` token is read-only for them. Since 2026-12-02 GitHub's default
  Actions policy blocks `pull_request_target` on public repos, so every run
  ended in `startup_failure`. A `push` run always gets the repository's own
  token, whoever authored the PR, and runs the base-branch workflow.
- `.github/workflows/release-please.yml` has a `release-tracking` job, gated on
  `release_created == 'true'`, that passes `tag_name` to released mode in-line.
  A release created by a token does not reliably trigger `release: published`
  workflows.

## Consumer example

Available from the first release after v4.0.0. The caller job needs
`issues: write`.

```yaml
# .github/workflows/release-tracking.yml
name: Release Tracking
on:
  push:
    branches: [development]

jobs:
  resolve:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: read
    outputs:
      pr-number: ${{ steps.pr.outputs.number }}
    steps:
      - id: pr
        env:
          GH_TOKEN: ${{ github.token }}
          BASE: ${{ github.ref_name }}
        run: |
          # Two statements, not a pipeline: the default shell has no pipefail,
          # so a failed `gh api` piped into jq would yield an empty number.
          # The commit-to-PR association can lag the push: retry, and fail if
          # the call itself never succeeds.
          number=""
          failed=0
          for ((i = 1; i <= 5; i++)); do
            if pulls=$(gh api "repos/${GITHUB_REPOSITORY}/commits/${GITHUB_SHA}/pulls"); then
              failed=0
              number=$(jq -r --arg base "${BASE}" \
                '[.[] | select(.merged_at != null and .base.ref == $base)] | first | .number // empty' \
                <<<"${pulls}")
              if [ -n "${number}" ]; then break; fi
            else
              failed=1
            fi
            if [ "${i}" -lt 5 ]; then sleep 10; fi
          done
          if [ -z "${number}" ] && [ "${failed}" -eq 1 ]; then exit 1; fi
          echo "number=${number}" >> "${GITHUB_OUTPUT}"

  fixed:
    needs: resolve
    if: needs.resolve.outputs.pr-number != ''
    permissions:
      contents: read
      issues: write
      pull-requests: read
    uses: Claire-s-Monster/ci-framework/.github/workflows/reusable-release-tracking.yml@<tag>
    with:
      pr-number: ${{ needs.resolve.outputs.pr-number }}
```

Callers that still trigger on a merged `pull_request` event can omit
`pr-number`; the workflow then reads the event payload.

Catch-up sweep, for merges the push trigger missed (add `schedule:` to `on:`):

```yaml
  sweep:
    if: github.event_name == 'schedule'
    permissions:
      contents: read
      issues: write
      pull-requests: read
    uses: Claire-s-Monster/ci-framework/.github/workflows/reusable-release-tracking.yml@<tag>
    with:
      sweep-days: "7"
```

Released mode, called right after your release is created:

```yaml
  release-tracking:
    needs: release
    if: needs.release.outputs.release_created == 'true'
    permissions:
      contents: read
      issues: write
      pull-requests: read
    uses: Claire-s-Monster/ci-framework/.github/workflows/reusable-release-tracking.yml@<tag>
    with:
      tag: ${{ needs.release.outputs.tag_name }}
```

Optional inputs: `pr-number` (fixed mode from a `push` caller), `sweep-days`
(catch-up sweep window in days), `development-branch` (default
`development`), `fixed-label`, `released-label`.

## Requirements

- Promote `development` to `main` with **merge commits**. A squash promotion
  rewrites the fix shas, so the containment check can never succeed.
- The calling job must grant `issues: write` (and `contents: read`,
  `pull-requests: read`).
