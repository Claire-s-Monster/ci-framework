"""Stub pixi/syft/grype executables and a runner for scripts/dependency_audit.py.

The stubs log every call to $FAKE_LOG. `pixi exec -s SPEC TOOL ...` delegates to
the TOOL stub on PATH, so a test sees both the pixi line and the tool line.

Stub knobs (environment variables):
  FAKE_INSTALL_RC / FAKE_INSTALL_OUT   result of the pixi install
  FAKE_TASKS / FAKE_TASKS_RC           what the pixi task list prints / its exit code
  FAKE_MODE                            result of the pixi task run
  FAKE_SYFT_RC / FAKE_SYFT_EMPTY       syft exit code / write no SBOM
  FAKE_GRYPE_RC / FAKE_GRYPE_EMPTY     grype exit code / write no report
  FAKE_GRYPE_JSON                      path of a file copied to the grype report
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

FAKE_PIXI = """#!/usr/bin/env bash
echo "pixi $*" >> "$FAKE_LOG"
case "$1" in
  install)
    [ -n "$FAKE_INSTALL_OUT" ] && echo "$FAKE_INSTALL_OUT"
    exit "${FAKE_INSTALL_RC:-0}" ;;
  task)
    echo "${FAKE_TASKS:-vuln-scan}"
    exit "${FAKE_TASKS_RC:-0}" ;;
  exec)
    shift 3
    exec "$@" ;;
  run)
    echo "cwd=$PWD" >> "$FAKE_LOG"
    case "$FAKE_MODE" in
      crash) echo "Traceback (most recent call last):"; echo "  httpx.TypeError"; exit 1 ;;
      marker) echo "AUDIT_TOOL_ERROR: grype rc=1"; exit 1 ;;
      sig139) echo "audit started"; exit 139 ;;
      sig137) echo "audit started"; exit 137 ;;
      vuln) echo "VULNERABILITY: pkg 1.0 has CVE-0000-0000"; exit 1 ;;
      missing) echo "syft: command not found"; exit 127 ;;
      ok) echo "No known vulnerabilities"; exit 0 ;;
    esac
    exit 99 ;;
esac
exit 98
"""

FAKE_SYFT = """#!/usr/bin/env bash
echo "syft $*" >> "$FAKE_LOG"
if [ "${FAKE_SYFT_RC:-0}" -ne 0 ]; then
  echo "syft: boom" >&2
  exit "$FAKE_SYFT_RC"
fi
if [ -z "$FAKE_SYFT_EMPTY" ]; then
  for arg in "$@"; do
    case "$arg" in syft-json=*) echo '{}' > "${arg#syft-json=}" ;; esac
  done
fi
exit 0
"""

FAKE_GRYPE = """#!/usr/bin/env bash
echo "grype $*" >> "$FAKE_LOG"
out=""
while [ $# -gt 0 ]; do
  [ "$1" = "--file" ] && out="$2"
  shift
done
if [ -z "$FAKE_GRYPE_EMPTY" ] && [ -n "$out" ]; then
  if [ -n "$FAKE_GRYPE_JSON" ]; then
    cp "$FAKE_GRYPE_JSON" "$out"
  else
    echo '{"matches": []}' > "$out"
  fi
fi
exit "${FAKE_GRYPE_RC:-0}"
"""


@dataclass(frozen=True)
class AuditRun:
    proc: subprocess.CompletedProcess[str]
    calls: list[str]
    outputs: dict[str, str]
    summary: str
    project: Path
    runner: Path


def install_stubs(bindir: Path) -> None:
    bindir.mkdir(parents=True, exist_ok=True)
    for name, body in (("pixi", FAKE_PIXI), ("syft", FAKE_SYFT), ("grype", FAKE_GRYPE)):
        tool = bindir / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)


def run_audit(
    tmp_path: Path,
    script: Path,
    *,
    project: str = "pkg",
    env_dirs: tuple[str, ...] = ("default",),
    empty_env_dirs: tuple[str, ...] = (),
    manifest: str | None = "pyproject.toml",
    files: dict[str, str] | None = None,
    runner_files: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
    **env: str,
) -> AuditRun:
    """Run `script` under python3 in tmp_path/work with the stubs on PATH.

    `project` is the directory created for the project (relative to the working
    directory); the script is pointed at it through AUDIT_PROJECT_DIR unless the
    caller overrides that variable. `env_dirs` get a non-empty `.pixi/envs/<name>`,
    `empty_env_dirs` an empty one. `files` are written relative to the project,
    `runner_files` relative to RUNNER_TEMP. `extra_env` is a dict form of the
    `**env` overrides for callers that build the mapping dynamically.
    """
    work = tmp_path / "work"
    proj = work / project
    proj.mkdir(parents=True, exist_ok=True)
    if manifest:
        (proj / manifest).write_text("", encoding="utf-8")
    for name in env_dirs:
        (proj / ".pixi" / "envs" / name / "conda-meta").mkdir(parents=True)
    for name in empty_env_dirs:
        (proj / ".pixi" / "envs" / name).mkdir(parents=True)
    for rel, text in (files or {}).items():
        target = proj / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    runner = (tmp_path / "runner").resolve()
    runner.mkdir()
    for rel, text in (runner_files or {}).items():
        target = runner / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    bindir = tmp_path / "bin"
    install_stubs(bindir)
    log = tmp_path / "calls.log"
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    for path in (log, output, summary):
        path.touch()
    environ = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "RUNNER_TEMP": str(runner),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "FAKE_LOG": str(log),
        "AUDIT_PROJECT_DIR": project,
        "PIXI_ENV": "ci",
        "PIXI_VER": "v0.82.0",
        **(extra_env or {}),
        **env,
    }
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(script)],
        cwd=work,
        env=environ,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(
        line.split("=", 1) for line in output.read_text().splitlines() if "=" in line
    )
    return AuditRun(
        proc=proc,
        calls=log.read_text().splitlines(),
        outputs=outputs,
        summary=summary.read_text(),
        project=proj.resolve(),
        runner=runner,
    )
