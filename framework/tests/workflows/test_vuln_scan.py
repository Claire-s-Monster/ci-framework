"""Contract tests for the syft + grype `vuln-scan` task (#546)."""

from __future__ import annotations

import os
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "vuln-scan.sh"

FAKE_SYFT = """#!/usr/bin/env bash
echo "syft $*" >> "$FAKE_LOG"
if [ "${FAKE_SYFT_RC:-0}" -ne 0 ]; then
  echo "syft: boom" >&2
  exit "$FAKE_SYFT_RC"
fi
for arg in "$@"; do
  case "$arg" in syft-json=*) echo '{}' > "${arg#syft-json=}" ;; esac
done
exit 0
"""

FAKE_GRYPE = """#!/usr/bin/env bash
echo "grype $*" >> "$FAKE_LOG"
echo "grype table output"
exit "${FAKE_GRYPE_RC:-0}"
"""

FAKE_PIXI = """#!/usr/bin/env bash
echo "pixi $*" >> "$FAKE_LOG"
mkdir -p ".pixi/envs/$3"
exit "${FAKE_PIXI_RC:-0}"
"""


def _pyproject() -> dict:
    return tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _run_script(tmp_path: Path, *, with_env: bool = True, **fake_env: str):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("syft", FAKE_SYFT), ("grype", FAKE_GRYPE), ("pixi", FAKE_PIXI)):
        tool = bindir / name
        tool.write_text(body, encoding="utf-8")
        tool.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    if with_env:
        (work / ".pixi" / "envs" / "default").mkdir(parents=True)
    log = tmp_path / "calls.log"
    log.touch()
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "FAKE_LOG": str(log),
        **fake_env,
    }
    proc = subprocess.run(  # noqa: S603
        ["bash", str(SCRIPT)],  # noqa: S607
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, log.read_text().splitlines()


def test_audit_environment_is_isolated_and_has_scanners():
    data = _pyproject()["tool"]["pixi"]
    env = data["environments"]["audit"]
    assert env["features"] == ["audit"]
    assert env["no-default-feature"] is True
    deps = data["feature"]["audit"]["dependencies"]
    assert set(deps) == {"syft", "grype"}


def test_vuln_scan_task_lives_in_audit_feature_and_runs_the_script():
    pixi = _pyproject()["tool"]["pixi"]
    # no-default-feature: a base task would be invisible inside the audit env.
    assert "vuln-scan" not in pixi["tasks"]
    task = pixi["feature"]["audit"]["tasks"]["vuln-scan"]
    assert "scripts/vuln-scan.sh" in task


def test_safety_check_is_a_deprecated_alias_without_pip_audit():
    tasks = _pyproject()["tool"]["pixi"]["tasks"]
    alias = tasks["safety-check"]
    assert "DEPRECATED" in alias
    assert ">&2" in alias
    assert "pixi run -e audit vuln-scan" in alias
    assert "safety-check-impl" not in tasks
    assert "pip-audit" not in alias
    assert "PYSEC" not in str(tasks)


def test_tiered_template_ships_audit_env_task_and_alias():
    data = tomllib.loads(
        (REPO_ROOT / "templates" / "pyproject-tiered-template.toml").read_text(
            encoding="utf-8"
        )
    )
    pixi = data["tool"]["pixi"]
    env = pixi["environments"]["audit"]
    assert env["features"] == ["audit"]
    assert env["no-default-feature"] is True
    assert set(pixi["feature"]["audit"]["dependencies"]) == {"syft", "grype"}
    assert "scripts/vuln-scan.sh" in pixi["feature"]["audit"]["tasks"]["vuln-scan"]
    assert "safety-check-impl" not in pixi["tasks"]
    alias = pixi["tasks"]["safety-check"]
    assert "DEPRECATED" in alias
    assert "pixi run -e audit vuln-scan" in alias
    assert "pip-audit" not in alias


def test_grype_config_policy():
    text = (REPO_ROOT / ".grype.yaml").read_text(encoding="utf-8")
    config = yaml.safe_load(text)
    assert config == {"check-for-app-update": False, "ignore": []}
    assert "review-by" in text


def test_script_uses_strict_mode_and_files_not_pipes():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    assert "| grype" not in text
    assert "syft-json=" in text


def test_script_installs_missing_env(tmp_path):
    proc, calls = _run_script(tmp_path, with_env=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls[0] == "pixi install -e default"


def test_script_syncs_env_even_when_directory_exists(tmp_path):
    proc, calls = _run_script(tmp_path, with_env=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls[0] == "pixi install -e default"


def test_pixi_install_failure_is_a_tool_error(tmp_path):
    proc, calls = _run_script(tmp_path, with_env=True, FAKE_PIXI_RC="4")
    assert proc.returncode == 4
    assert "AUDIT_TOOL_ERROR: pixi install -e default rc=4" in proc.stdout.splitlines()
    assert not any(c.startswith(("syft", "grype")) for c in calls)


def test_script_clean_scan_uses_sbom_file_and_defaults(tmp_path):
    proc, calls = _run_script(tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "AUDIT_TOOL_ERROR" not in proc.stdout
    assert calls[0] == "pixi install -e default"
    calls = calls[1:]
    assert calls[0].startswith("syft scan dir:.pixi/envs/default -o syft-json=")
    assert calls[1].startswith("grype sbom:")
    assert "--config .grype.yaml -o table --fail-on high" in calls[1]
    sbom = calls[1].split()[1].removeprefix("sbom:")
    assert not Path(sbom).exists(), "temp SBOM must be cleaned up"


def test_script_honours_env_overrides(tmp_path):
    proc, calls = _run_script(tmp_path, VULN_SCAN_FAIL_ON="critical")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert calls[-1].endswith("--fail-on critical")


def test_syft_failure_is_a_tool_error(tmp_path):
    proc, calls = _run_script(tmp_path, FAKE_SYFT_RC="1")
    assert proc.returncode == 1
    assert "AUDIT_TOOL_ERROR: syft rc=1" in proc.stdout.splitlines()
    assert not any(c.startswith("grype") for c in calls), "grype must not run"


def test_grype_findings_exit_2_without_marker(tmp_path):
    proc, _calls = _run_script(tmp_path, FAKE_GRYPE_RC="2")
    assert proc.returncode == 2
    assert "AUDIT_TOOL_ERROR" not in proc.stdout


@pytest.mark.parametrize("rc", [1, 3, 127])
def test_grype_other_failure_is_a_tool_error(tmp_path, rc):
    proc, _calls = _run_script(tmp_path, FAKE_GRYPE_RC=str(rc))
    assert proc.returncode == rc
    assert f"AUDIT_TOOL_ERROR: grype rc={rc}" in proc.stdout.splitlines()
