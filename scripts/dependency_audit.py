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

Outputs to GITHUB_OUTPUT: `status` (ok, findings, crashed, missing-tool),
`artifact-suffix`, and for the built-in scan `grype-json` (the report path).

Standard library only, so the reusable workflows can run this as an inline
`shell: python3 {0}` step. The step body in reusable-ci.yml and
reusable-security.yml must stay byte-identical to this file (enforced by
framework/tests/workflows/test_dependency_audit_workflows.py).
"""

# ci-framework-security-step: dependency-audit
from __future__ import annotations

import json
import os
import re
import subprocess  # noqa: S404
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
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
    environ: Mapping[str, str] = field(compare=False, repr=False)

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
        pixi_version=_setting(environ, "PIXI_VER", ""),
        artifact_suffix=_artifact_suffix(project_text),
        environ=environ,
    )
    if cfg.legacy:
        _check("audit-task", task, TASK_RE)
        _check("pixi-environment", pixi_env, ENV_RE)
    return cfg


def _append(environ: Mapping[str, str], env_key: str, text: str) -> None:
    target = environ.get(env_key)
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(text)


def write_output(environ: Mapping[str, str], key: str, value: str) -> None:
    _append(environ, "GITHUB_OUTPUT", f"{key}={value}\n")


def write_summary(environ: Mapping[str, str], text: str) -> None:
    _append(environ, "GITHUB_STEP_SUMMARY", text.rstrip("\n") + "\n")


def annotate(level: str, title: str, message: str) -> None:
    flat = " ".join(message.splitlines())
    print(f"::{level} title={title}::{flat}", flush=True)


def fail(environ: Mapping[str, str], message: str) -> None:
    annotate("error", "Dependency audit crashed", message)
    write_summary(environ, f"Dependency audit crashed: {message}")


def run(
    cmd: Sequence[str],
    cwd: Path | None = None,
    *,
    echo: bool = True,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    """Run `cmd` (a list, never a shell), streaming merged output; (rc, text)."""
    try:
        proc = subprocess.Popen(  # noqa: S603
            list(cmd),
            cwd=cwd,
            env=None if env is None else dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        raise AuditError(f"cannot execute {cmd[0]}: {exc}") from exc
    lines: list[str] = []
    for line in proc.stdout or ():
        if echo:
            print(line, end="", flush=True)
        lines.append(line)
    code = proc.wait()
    return (128 - code if code < 0 else code), "".join(lines)


def find_manifest(project: Path) -> Path:
    for name in ("pixi.toml", "pyproject.toml"):
        if (project / name).is_file():
            return project / name
    raise AuditError(f"no pixi.toml or pyproject.toml found in {project}")


def lock_hint(cfg: Config) -> str:
    try:
        text = (cfg.project / "pixi.lock").read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    match = LOCK_VERSION_RE.search(text)
    lock_v = match.group(1) if match else None
    return (
        "::error title=pixi lock schema unsupported::pixi.lock uses lock-file "
        f"schema v{lock_v or 'unknown'}, which the pinned pixi CLI "
        f"({cfg.pixi_version}) cannot read. Raise this workflow's 'pixi-version' "
        f"input to a pixi release that supports schema v{lock_v or '?'} (schema "
        "v7 requires pixi >= v0.68.0), or regenerate pixi.lock with pixi "
        f"{cfg.pixi_version}. See "
        "https://github.com/Claire-s-Monster/ci-framework/issues/250"
    )


def pixi_install(cfg: Config, env_name: str) -> None:
    cmd = [
        "pixi",
        "install",
        "--manifest-path",
        str(find_manifest(cfg.project)),
        "-e",
        env_name,
    ]
    code, output = run(cmd)
    if code != 0:
        if "lock file version" in output.lower():
            print(lock_hint(cfg), flush=True)
        raise AuditError(f"environment install failed (rc={code}): {' '.join(cmd)}")


def non_empty(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def severity_rank(value: str) -> int:
    name = value.lower()
    return SEVERITIES.index(name) if name in SEVERITIES else -1


def table_cell(value: object) -> str:
    # Package names come from scanned metadata: keep them inert in markdown.
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("!", "\\!")
        .replace("<", "&lt;")
        .replace("`", "'")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def summary_rows(data: dict, threshold: str) -> list[list[str]]:
    floor = SEVERITIES.index(threshold)
    ranked: list[tuple[int, list[str]]] = []
    for match in data.get("matches") or []:
        vuln = match.get("vulnerability") or {}
        artifact = match.get("artifact") or {}
        severity = str(vuln.get("severity") or "Unknown")
        rank = severity_rank(severity)
        if rank < floor:
            continue
        versions = (vuln.get("fix") or {}).get("versions") or []
        fixed = ", ".join(str(item) for item in versions) or "-"
        ranked.append(
            (
                rank,
                [
                    str(vuln.get("id") or "?"),
                    str(artifact.get("name") or "?"),
                    str(artifact.get("version") or "?"),
                    severity,
                    fixed,
                ],
            )
        )
    ranked.sort(key=lambda item: -item[0])
    return [cells for _rank, cells in ranked]


def render_summary(report: Path, cfg: Config) -> None:
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AuditError(f"grype report {report} is not readable JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AuditError(f"grype report {report} is not a JSON object")
    rows = summary_rows(data, cfg.threshold)
    lines = [f"### Dependency audit (pixi environment `{cfg.scan_env}`)", ""]
    if not rows:
        lines.append(f"No vulnerabilities at or above `{cfg.threshold}`.")
    else:
        shown = rows[:SUMMARY_ROWS]
        note = (
            ""
            if len(shown) == len(rows)
            else f" (showing the first {len(shown)} of {len(rows)})"
        )
        lines += [
            f"{len(rows)} vulnerabilities at or above `{cfg.threshold}`{note}.",
            "",
            "| ID | Package | Version | Severity | Fixed in |",
            "|---|---|---|---|---|",
        ]
        lines += [
            "| " + " | ".join(table_cell(cell) for cell in cells) + " |"
            for cells in shown
        ]
    write_summary(cfg.environ, "\n".join(lines))


def builtin_scan(cfg: Config) -> tuple[str, int]:
    pixi_install(cfg, cfg.scan_env)
    env_dir = cfg.project / ".pixi" / "envs" / cfg.scan_env
    if not env_dir.is_dir() or not any(env_dir.iterdir()):
        raise AuditError(
            f"pixi environment {cfg.scan_env!r} is missing or empty at {env_dir} "
            "after the install; with pixi's detached-environments setting the "
            "environment lives outside the project directory and cannot be "
            "scanned from there"
        )
    work = (
        Path(cfg.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
        / "dependency-audit"
    )
    work.mkdir(parents=True, exist_ok=True)
    sbom = work / "sbom.syft.json"
    report = work / "grype-results.json"
    for stale in (sbom, report):
        stale.unlink(missing_ok=True)
    code, _ = run(
        [
            "pixi",
            "exec",
            "-s",
            SYFT_SPEC,
            "syft",
            "scan",
            f"dir:{env_dir}",
            "-o",
            f"syft-json={sbom}",
        ],
        env=dict(cfg.environ),
    )
    if code != 0 or not non_empty(sbom):
        raise AuditError(f"syft failed or wrote no SBOM (rc={code})")
    grype_cmd = [
        "pixi",
        "exec",
        "-s",
        GRYPE_SPEC,
        "grype",
        f"sbom:{sbom}",
        "--fail-on",
        cfg.threshold,
        "-o",
        "json",
        "--file",
        str(report),
    ]
    grype_config = cfg.project / ".grype.yaml"
    if grype_config.is_file():
        grype_cmd += ["--config", str(grype_config)]
    code, _ = run(grype_cmd, env=dict(cfg.environ))
    if code not in (0, GRYPE_FINDINGS_RC):
        raise AuditError(f"grype failed (rc={code})")
    if not non_empty(report):
        raise AuditError(f"grype wrote no report (rc={code})")
    write_output(cfg.environ, "grype-json", str(report))
    write_output(cfg.environ, "artifact-suffix", cfg.artifact_suffix)
    render_summary(report, cfg)
    return ("ok", 0) if code == 0 else ("findings", code)


def classify_legacy(cfg: Config, code: int, output: str) -> tuple[str, int]:
    if code == 0:
        return "ok", 0
    if code == 127:
        # 127 = command not found: the audit tool is not installed, which is a
        # setup gap, not a vulnerability finding.
        annotate(
            "warning",
            "Audit tool missing",
            f"The audit tool for task '{cfg.task}' is not installed in env "
            f"{cfg.pixi_env} (exit 127); skipping dependency audit.",
        )
        return "missing-tool", 0
    if (
        code > 128
        or "Traceback (most recent call last)" in output
        or TOOL_ERROR_RE.search(output)
    ):
        # A traceback, an AUDIT_TOOL_ERROR line (syft/grype failed as tools),
        # or an exit above 128 (killed by a signal) means the audit tool itself
        # crashed, so the audit did not complete; that is not a finding.
        annotate(
            "error",
            "Dependency audit tool crashed",
            "The dependency audit did not complete because the audit tool "
            f"crashed (traceback or killed by signal, exit {code}); this is not "
            "a vulnerability finding. Check the audit tool and its dependencies.",
        )
        write_summary(
            cfg.environ,
            f"Dependency audit tool crashed (exit {code}); the audit did not "
            "complete and this is not a vulnerability finding.",
        )
        return "crashed", code
    return "findings", code


def legacy_audit(cfg: Config) -> tuple[str, int]:
    pixi_install(cfg, cfg.pixi_env)
    list_code, listing = run(
        ["pixi", "task", "list", "-e", cfg.pixi_env],
        cwd=cfg.project,
        echo=False,
        env=dict(cfg.environ),
    )
    if list_code != 0:
        raise AuditError(
            f"pixi task listing failed (exit {list_code}) for environment "
            f"{cfg.pixi_env}; cannot tell whether audit-task {cfg.task!r} is defined"
        )
    # Exact task-name match: split the listing into tokens, so a longer name
    # (e.g. audit-task-x-extra) is not mistaken for the task.
    if cfg.task not in {tok for tok in re.split(r"[,\s]+", listing) if tok}:
        raise AuditError(
            f"audit-task {cfg.task!r} is not defined in pixi environment "
            f"{cfg.pixi_env}; define it, or leave audit-task at its default to "
            "use the built-in scan"
        )
    print(f"Running project audit task {cfg.task}...", flush=True)
    code, output = run(
        ["pixi", "run", "-e", cfg.pixi_env, cfg.task],
        cwd=cfg.project,
        env=dict(cfg.environ),
    )
    return classify_legacy(cfg, code, output)


def main(environ: Mapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    status, code = "crashed", 1
    try:
        cfg = load_config(env)
        status, code = legacy_audit(cfg) if cfg.legacy else builtin_scan(cfg)
    except AuditError as exc:
        fail(env, str(exc))
    except Exception as exc:  # noqa: BLE001 - any bug must still report a crash
        fail(env, f"unexpected {type(exc).__name__}: {exc}")
    write_output(env, "status", status)
    return code


if __name__ == "__main__":
    sys.exit(main())
