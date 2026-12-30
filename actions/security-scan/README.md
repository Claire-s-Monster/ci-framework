# Security Scan Action

Comprehensive multi-tool security scanning action with SARIF integration and configurable security levels.

## Overview

This action provides unified security scanning by integrating multiple security tools:

- **bandit** - AST-based security analysis for Python code
- **syft + grype** - SBOM and vulnerability scanning of the installed pixi environment (including native conda packages)
- **pip-audit** - Package auditing for known vulnerabilities
- **semgrep** - Pattern-based security detection
- **Trivy** - Container scanning and SBOM generation

## Features

- 🔒 **Multi-level Security**: Configurable security levels (low/medium/high/critical)
- 🚀 **Parallel Execution**: Run scans in parallel for faster results
- 📊 **SARIF Integration**: Upload results to GitHub Security tab
- 📦 **SBOM Generation**: Software Bill of Materials for supply chain security
- ⚡ **Fail-fast Mode**: Stop on first critical vulnerability
- 📈 **Comprehensive Reporting**: Detailed vulnerability counts and analysis

## Usage

### Basic Usage

```yaml
- name: Security Scan
  uses: ./actions/security-scan
  with:
    security-level: 'medium'
```

### Advanced Usage

```yaml
- name: Comprehensive Security Scan
  uses: ./actions/security-scan
  with:
    security-level: 'high'
    timeout: 900
    parallel: true
    enable-semgrep: true
    enable-trivy: true
    sarif-upload: true
    sbom-generation: true
    fail-fast: false
```

## Inputs

| Input | Description | Required | Default |
|-------|-------------|----------|---------|
| `security-level` | Security level (low/medium/high/critical) | No | `medium` |
| `timeout` | Timeout in seconds | No | `600` |
| `parallel` | Execute scans in parallel | No | `true` |
| `project-dir` | Project directory to scan | No | `.` |
| `config-file` | Custom configuration file | No | `` |
| `fail-fast` | Fail on first critical vulnerability | No | `true` |
| `reports-dir` | Reports output directory | No | `security-reports` |
| `package-manager` | Package manager (auto/pixi/poetry/hatch/pip) | No | `auto` |
| `enable-bandit` | Enable bandit scanning | No | `true` |
| `enable-grype` | Enable syft + grype scanning of the installed pixi env (must be installed first) | No | `true` |
| `enable-safety` | **Deprecated and ignored** (replaced by grype, #546); setting it to a non-default value emits a warning | No | `true` |
| `enable-pip-audit` | Enable pip-audit scanning | No | `true` |
| `enable-semgrep` | Enable semgrep scanning | No | `false` |
| `enable-trivy` | Enable Trivy scanning | No | `false` |
| `sarif-upload` | Upload SARIF to GitHub Security | No | `true` |
| `sbom-generation` | Generate SBOM | No | `false` |
| `pixi-version` | Pixi CLI version for setup-pixi (binary version, not the action tag). Must support the consumer lockfile schema: pixi >= v0.68.0 is required for pixi.lock schema v7. CI and local solves should use the same pixi version, otherwise a lock solved in CI can differ from one solved locally (#386). | No | `v0.82.0` |

## Required Caller Permissions

This action is a **composite** action, so it cannot declare its own `permissions:` block — it always runs with whatever permissions the calling job was granted. For the SARIF upload to reach the code-scanning API, the calling job must grant:

```yaml
permissions:
  contents: read
  security-events: write
```

`contents: read` is needed for checkout; `security-events: write` is needed for the SARIF upload step.

If the calling job doesn't grant `security-events: write`, the SARIF upload fails with a 403 while the rest of the scan still completes normally — the missing permission is easy to miss.

The `github-token` input defaults to `${{ github.token }}` (the calling job's own token). If the calling workflow can't grant `security-events: write` directly — for example, some fork-based or cross-repository scenarios — pass a PAT with `security_events` scope via `github-token` instead.

Setting `sarif-upload: 'false'` disables the upload entirely, in which case no elevated permission is required.

## Bandit SARIF Findings Require a Formatter Plugin

bandit has no built-in SARIF writer. The `-f sarif` output format only works when the `bandit-sarif-formatter` plugin is installed alongside bandit itself.

This action installs its tools from the caller's own pixi environment — whichever one the `pixi-environment` input points at (default `quality-extended`) — not from anything bundled with the action. That means the action cannot supply the plugin for you; if you want bandit's findings in the uploaded SARIF, you need to add `bandit-sarif-formatter` to that environment in your own `pyproject.toml`.

Skipping it doesn't break the scan: bandit still runs and still reports findings, and other tools that emit SARIF natively (semgrep, Trivy) are unaffected. Only bandit's contribution to the combined SARIF is dropped, and the action surfaces this with a `::warning::` at runtime.

`bandit-sarif-formatter` is published on PyPI; add it as a pypi dependency on the feature matching your `pixi-environment` input:

```toml
[tool.pixi.feature.quality-extended.pypi-dependencies]
bandit-sarif-formatter = "*"
```

## Outputs

| Output | Description |
|--------|-------------|
| `success` | Whether all scans passed |
| `security-level` | Security level executed |
| `execution-time` | Total execution time |
| `vulnerabilities-found` | Total vulnerabilities found |
| `critical-vulnerabilities` | Critical vulnerabilities count |
| `high-vulnerabilities` | High vulnerabilities count |
| `medium-vulnerabilities` | Medium vulnerabilities count |
| `low-vulnerabilities` | Low vulnerabilities count |
| `tools-executed` | List of executed tools |
| `failed-tools` | List of failed tools |
| `failure-reason` | Primary failure reason |
| `reports-path` | Path to reports |
| `sarif-file` | Path to SARIF file |
| `sbom-file` | Path to SBOM file |

## Security Levels

### Low
- **Tools**: bandit (low severity)
- **Timeout**: 60s per tool
- **Fail on vulnerabilities**: No
- **Use case**: Development builds, rapid feedback

### Medium (Default)
- **Tools**: bandit, grype, pip-audit
- **Timeout**: 120s per tool
- **Fail on vulnerabilities**: Yes (critical/high only)
- **Use case**: PR validation, CI pipelines

### High
- **Tools**: bandit, grype, pip-audit, semgrep
- **Timeout**: 300s per tool
- **Fail on vulnerabilities**: Yes
- **Use case**: Release builds, security audits

### Critical
- **Tools**: bandit, grype, pip-audit, semgrep, Trivy
- **Timeout**: 600s per tool
- **Fail on vulnerabilities**: Yes (strict thresholds)
- **Use case**: Production deployments, compliance

## Integration Examples

### Standard CI Pipeline

```yaml
name: CI Pipeline
on: [push, pull_request]

jobs:
  security:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write
    steps:
      - uses: actions/checkout@v4

      - name: Security Scan
        uses: ./actions/security-scan
        with:
          security-level: 'medium'
          sarif-upload: true

      - name: Upload Security Reports
        uses: actions/upload-artifact@v3
        if: always()
        with:
          name: security-reports
          path: security-reports/
```

### Release Pipeline with Full Security

```yaml
name: Release Pipeline
on:
  push:
    tags: ['v*']

jobs:
  security:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write
    steps:
      - uses: actions/checkout@v4

      - name: Comprehensive Security Scan
        uses: ./actions/security-scan
        with:
          security-level: 'critical'
          enable-semgrep: true
          enable-trivy: true
          sbom-generation: true
          timeout: 1200
```

### Matrix Testing with Different Security Levels

```yaml
name: Security Matrix
on: [push, pull_request]

jobs:
  security:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      security-events: write
    strategy:
      matrix:
        security-level: [low, medium, high]
    steps:
      - uses: actions/checkout@v4

      - name: Security Scan - ${{ matrix.security-level }}
        uses: ./actions/security-scan
        with:
          security-level: ${{ matrix.security-level }}
```

## Output Artifacts

The action generates several artifacts:

### Security Reports
- `pixi-install.log` - full `pixi install` output for the scan environment (its last 50 lines are also printed to the job log when the install fails)
- `bandit-results.json` - Bandit scan results
- `sbom.syft.json` - syft SBOM of the pixi environment
- `grype-results.json` - grype vulnerability results
- `pip-audit-results.json` - Pip-audit findings
- `semgrep-results.json` - Semgrep pattern matches
- `trivy-results.json` - Trivy scan results

### SARIF Files
- `security-unified.sarif` - Combined SARIF report (the only SARIF file in the artifact)

Per-tool SARIF is written to a private per-run directory, merged into
`security-unified.sarif` and deleted, so `bandit.sarif`, `semgrep.sarif` and
`trivy.sarif` are no longer in the artifact. A tool's SARIF is merged only if
the tool exited as expected (bandit 0 or 1, semgrep 0, trivy 0); if a caller
config makes semgrep or trivy exit nonzero, their SARIF is ignored with a
`::warning::`.

### SBOM Files
- `trivy-sbom.json` - Software Bill of Materials

## Troubleshooting

### Common Issues

#### Tool Installation Failures
```yaml
- name: Pre-install Security Tools
  run: |
    pixi exec -s syft -s grype syft version
    pixi exec -s syft -s grype grype --version
    # For semgrep: pip install semgrep
    # For trivy: see installation steps in action
```

#### Timeout Issues
```yaml
- name: Security Scan with Extended Timeout
  uses: ./actions/security-scan
  with:
    timeout: 1200  # 20 minutes
    parallel: false  # Sequential for debugging
```

#### SARIF Upload Failures
```yaml
- name: Security Scan without SARIF
  uses: ./actions/security-scan
  with:
    sarif-upload: false  # Disable if issues
```

### Configuration Files

#### Custom Bandit Configuration
Create `.bandit` in project root:
```yaml
exclude_dirs:
  - tests/
  - test_*
skips:
  - B101  # Skip assert statements
```

#### Grype Ignore Policy
grype reads `.grype.yaml` from the working directory when it exists. Every
`ignore` entry must carry a vulnerability id, a package, a reason
(conda-forge backport / CPE mismatch / not applicable) and a review-by date:
```yaml
ignore:
  # reason: conda-forge backport (fix applied in build string, version unchanged)
  # review-by: 2027-03-01
  - vulnerability: CVE-2024-12345
    package:
      name: openssl
```

The target pixi environment must be installed (`pixi install -e <env>`)
before the action runs; grype scans the installed `.pixi/envs/<env>` directory
(including native conda packages) via a syft SBOM. A missing environment, or a
syft/grype error, marks `grype` as a failed tool and emits an `::error`
annotation.

## Security Best Practices

1. **Progressive Security**: Start with `low` level, gradually increase
2. **Tool Selection**: Enable additional tools based on project needs
3. **SARIF Integration**: Always upload SARIF for GitHub Security tab
4. **SBOM Generation**: Enable for supply chain visibility
5. **Regular Updates**: Keep security tools updated
6. **Baseline Management**: Track and approve acceptable vulnerabilities

## Contributing

When contributing to this action:

1. Test all security levels
2. Validate SARIF output format
3. Ensure backward compatibility
4. Update documentation for new features
5. Add integration tests for new tools

## Changelog

### v0.0.1
- Initial implementation
- Multi-tool integration (bandit, grype, pip-audit, semgrep, Trivy)
- Configurable security levels
- SARIF output support
- SBOM generation
- Parallel execution support
