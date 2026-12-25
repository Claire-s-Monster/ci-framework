# SAST Sweep

`reusable-sast-sweep.yml` runs Semgrep over the **whole repository** (not a
diff) on a schedule and keeps exactly one GitHub issue per finding. Use it to
surface findings that already exist in a codebase; pull-request scanning stays
with `reusable-ci.yml`.

Codex-based review is not included: the sweep is Semgrep only.

## Usage

Copy `templates/github/workflows/sast-sweep-template.yml` to
`.github/workflows/sast-sweep.yml`. The caller must grant the permissions:

```yaml
permissions:
  contents: read
  issues: write
```

## Inputs

| Input | Type | Default | Purpose |
|-------|------|---------|---------|
| `semgrep-ci-framework-rules` | boolean | `true` | Also scan with the rules in ci-framework `rules/semgrep` |
| `semgrep-configs` | string | `p/python p/security-audit` | Space-separated registry ids or caller repo paths |
| `label` | string | `sast-sweep` | Label on every sweep issue; created if missing |
| `max-new-issues` | number | `20` | Cap on new issues per sweep; overflow is reported and filed by a later sweep |
| `close-fixed` | boolean | `true` | Close open issues whose finding is no longer detected |
| `dry-run` | boolean | `false` | Log intended actions, write nothing |

No secrets are needed; the job uses `github.token`.

## Deduplication

Each finding gets a 16-hex fingerprint: `sha256(rule id, path, matched source
with whitespace normalised)`. Line numbers are excluded, so a finding that moves
within a file keeps its issue. The fingerprint is stored in a hidden marker in
the issue body (`<!-- sast-sweep: fp=... rule=... -->`). Issues without the
marker are never touched. Finding text is treated as untrusted: comment
delimiters are stripped so a finding cannot forge a marker.

| Situation | Action |
|-----------|--------|
| New fingerprint | Open an issue (up to `max-new-issues`) |
| Open issue, finding changed (line, message, severity, source) | Update the body |
| Open issue, only the scanned sha changed | Nothing: no API write |
| Open issue, finding gone | Close as completed and comment `Not detected in sweep at <sha>` (`close-fixed`) |
| Open issue, finding gone, but a person changed the issue since the sweep listed it | Left open; the next sweep decides |
| Open issue, finding gone, but a person reopened it after an auto-close | Left open (close it by hand when done) |
| Closed issue, closed by a person | Left closed |
| Closed issue, closed by an earlier sweep (hidden `auto-closed` marker and the last close event is the sweep's), finding detected again | Reopen and update the body |
| Closed issue, auto-closed, then reopened and re-closed by a person | Left closed (the person triaged it) |
| Closed issue, auto-closed, closure comment failed | The next sweep posts the comment, once |

**Closed means triaged.** Closing a sweep issue by hand marks the finding as a
false positive or accepted risk; the sweep does not reopen it. Delete the
issue's marker or open a new issue manually if it must be tracked again. Only
issues the sweep closed itself as fixed are reopened, so a rule that was
temporarily left out of `semgrep-configs` cannot silently bury findings. "The
sweep itself" is decided from the issue's close/reopen events: the last close
must have been made by the issue author (the identity the sweep runs as).

The `Last seen at` sha and the sha in the location link are refreshed only
when another part of the body changes, so an unchanged finding costs no API
write. Rate-limited API calls (403/429 with `Retry-After` or an exhausted
`x-ratelimit-remaining`) are retried after the requested wait, up to 4
attempts and 120 seconds per wait; 5xx responses and transport errors
(connection reset, timeout) are retried with backoff for reads and edits only,
never for creates, which may already have been applied.

"Changed since the listing" compares the issue's state, title, body, comment
count, labels and assignees as well as `updated_at`, which has one-second
resolution.

The closure comment is tracked by a hidden `notice-pending` marker that is
written with the close and cleared once the comment is posted. A sweep that
finds the marker checks the issue's comments first, so the comment is never
duplicated; only the sweep's own notice made since the latest close counts. The
marker is removed from a fresh read of the body, so a person's edit is kept. If
the finding is detected again before the notice is posted, the notice is
dropped: the issue is reopened instead.

**Stale runs.** Before syncing, the sweep checks that the scanned sha is still
the head of the scanned branch. If the branch has moved on, the run writes
nothing and logs a notice: a newer sweep owns the results.

Identical code matched more than once in one file gets one issue per occurrence
(numbered in file order). `max-new-issues` must be a non-negative whole number.
A Semgrep run that exits non-zero fails the sweep, so a partial scan never
closes issues. Concurrent sweeps of one repository and label are serialised.

The sweep exits non-zero only on API or report-parse errors, not on findings.
