# Branch Policy

The `Branch Policy` workflow (`.github/workflows/branch-policy.yml`, check
`🔒 Validate PR Source`) runs on pull requests targeting `main` and enforces the
flow feature -> development -> main.

## Rules

A PR into `main` passes only when both hold:

1. **Same repository.** The head branch lives in this repository. A PR from a
   fork fails with `::error::PRs to main must come from a branch in <repo>`,
   even when the fork's branch is named `development` or `release/x`.
2. **Allowed branch name.** The head branch matches one of `development`,
   `release-please--branches--*`, `release/*`, `hotfix/*`, `dependabot/*`.

Without rule 1 the name check is spoofable: anyone can fork the repository and
name a branch `development`.

The workflow also re-runs when a PR is edited (`edited` trigger), so retargeting
a PR's base branch to `main` is checked. The check name is unchanged, so
required-status-check configuration is unaffected.

## Companion repository setting

A fork PR can also edit the workflow file itself. Set, under
Settings -> Actions -> General -> "Fork pull request workflows from outside
collaborators":

> Require approval for all outside collaborators

This is a GitHub setting, not code; it must be applied per repository.

## Safety notes

All `${{ }}` values reach the script through `env:`, never inline in `run:`
(issue #255). `framework/tests/workflows/test_branch_policy.py` guards this and
executes the script against same-repo, fork and disallowed-branch cases.
