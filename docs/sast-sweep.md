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
| Open issue, body changed (last-seen sha or line) | Update the body |
| Open issue, finding gone | Comment `Not detected in sweep at <sha>` and close as completed (`close-fixed`) |
| Closed issue | Left closed |

**Closed means triaged.** Closing a sweep issue by hand marks the finding as a
false positive or accepted risk; the sweep does not reopen it. Delete the
issue's marker or open a new issue manually if it must be tracked again.

The sweep exits non-zero only on API or report-parse errors, not on findings.
