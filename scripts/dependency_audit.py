#!/usr/bin/env python3
"""Dependency audit for the reusable CI and security workflows (#550).

The default audit builds an SBOM of an installed pixi environment and scans it
for known vulnerabilities, without any help from the consumer's pixi project.
Any other `audit-task` value runs that pixi task instead (the legacy path).

Inputs arrive only through environment variables:
  AUDIT_PROJECT_DIR         project directory (default ".")
  AUDIT_SCAN_ENV            pixi environment to scan (default "default")
  AUDIT_SEVERITY_THRESHOLD  negligible|low|medium|high|critical (default "high")
  AUDIT_TASK                "" or "vuln-scan" = built-in scan, else a pixi task
  PIXI_ENV                  pixi environment the legacy task runs in
  PIXI_VER                  pixi CLI version, only used in the lock-file hint

Outputs written to GITHUB_OUTPUT: `status` (ok, findings, crashed or
missing-tool) and, for the built-in scan, `grype-json` (the report path).

Standard library only, so the reusable workflows can run this as an inline
`shell: python3 {0}` step. The step body in reusable-ci.yml and
reusable-security.yml must stay byte-identical to this file (enforced by
framework/tests/workflows/test_dependency_audit_workflows.py).
"""

# ci-framework-security-step: dependency-audit
from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

SEVERITIES = ("negligible", "low", "medium", "high", "critical")
ENV_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
TASK_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
DIR_RE = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*")
TOOL_ERROR_RE = re.compile(r"^AUDIT_TOOL_ERROR:", re.MULTILINE)
LOCK_VERSION_RE = re.compile(r"^version:\s*(\d+)", re.MULTILINE)
SYFT_SPEC = "syft>=1.57"
GRYPE_SPEC = "grype>=0.122"
BUILTIN_TASKS = ("", "vuln-scan")
GRYPE_FINDINGS_RC = 2
SUMMARY_ROWS = 50


class AuditError(Exception):
    """A condition that ends the step with status=crashed."""


@dataclass(frozen=True)
class Config:
    project: Path
    scan_env: str
    threshold: str
    task: str
    pixi_env: str
    pixi_version: str
    artifact_suffix: str

    @property
    def legacy(self) -> bool:
        return self.task not in BUILTIN_TASKS


def _setting(environ: Mapping[str, str], key: str, default: str) -> str:
    # `or default`: a composite/step env var is exported even when empty.
    return (environ.get(key) or default).strip()


def _check(label: str, value: str, pattern: re.Pattern[str]) -> None:
    if pattern.fullmatch(value) is None:
        raise AuditError(
            f"invalid input: {label} {value!r} does not match {pattern.pattern}"
        )


def _artifact_suffix(project_text: str) -> str:
    """`-<slug>` of the project dir ('' for the root), for unique artifact names."""
    slug = re.sub(r"[^A-Za-z0-9_.]+", "-", project_text).strip("-.")
    return f"-{slug}" if slug else ""


def load_config(environ: Mapping[str, str]) -> Config:
    threshold = _setting(environ, "AUDIT_SEVERITY_THRESHOLD", "high")
    if threshold not in SEVERITIES:
        raise AuditError(
            f"invalid input: audit-severity-threshold {threshold!r} is not one of "
            + ", ".join(SEVERITIES)
        )
    scan_env = _setting(environ, "AUDIT_SCAN_ENV", "default")
    _check("audit-scan-environment", scan_env, ENV_RE)
    project_text = _setting(environ, "AUDIT_PROJECT_DIR", ".")
    _check("project directory (package-path)", project_text, DIR_RE)
    if ".." in project_text.split("/"):
        raise AuditError(
            f"invalid input: project directory (package-path) {project_text!r} "
            "must not contain '..'"
        )
    task = _setting(environ, "AUDIT_TASK", "vuln-scan")
    pixi_env = _setting(environ, "PIXI_ENV", "ci")
    cfg = Config(
        project=Path(project_text).resolve(),
        scan_env=scan_env,
        threshold=threshold,
        task=task,
        pixi_env=pixi_env,
        pixi_version=environ.get("PIXI_VER", ""),
        artifact_suffix=_artifact_suffix(project_text),
    )
    if cfg.legacy:
        _check("audit-task", task, TASK_RE)
        _check("pixi-environment", pixi_env, ENV_RE)
    return cfg


def _append(env_key: str, text: str) -> None:
    target = os.environ.get(env_key)
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)


def write_output(key: str, value: str) -> None:
    _append("GITHUB_OUTPUT", f"{key}={value}\n")


def write_summary(text: str) -> None:
    _append("GITHUB_STEP_SUMMARY", text.rstrip("\n") + "\n")


def annotate(level: str, title: str, message: str) -> None:
    flat = " ".join(message.splitlines())
    print(f"::{level} title={title}::{flat}", flush=True)


def fail(message: str) -> None:
    annotate("error", "Dependency audit crashed", message)
    write_summary(f"Dependency audit crashed: {message}")


def builtin_scan(cfg: Config) -> tuple[str, int]:
    raise AuditError("built-in scan is not implemented yet")


def legacy_audit(cfg: Config) -> tuple[str, int]:
    raise AuditError("audit-task path is not implemented yet")


def main(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    status, code = "crashed", 1
    try:
        cfg = load_config(env)
        status, code = legacy_audit(cfg) if cfg.legacy else builtin_scan(cfg)
    except AuditError as exc:
        fail(str(exc))
    except Exception as exc:  # noqa: BLE001 - any bug must still report a crash
        fail(f"unexpected {type(exc).__name__}: {exc}")
    write_output("status", status)
    return code


if __name__ == "__main__":
    sys.exit(main())
