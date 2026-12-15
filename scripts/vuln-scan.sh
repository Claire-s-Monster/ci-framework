#!/usr/bin/env bash
# vuln-scan.sh - syft SBOM of an installed pixi env, scanned by grype (#546).
#
# Env vars:
#   VULN_SCAN_ENV      pixi env to scan (default: default)
#   VULN_SCAN_FAIL_ON  grype --fail-on severity (default: high)
#
# Exit codes: 0 clean; 2 findings at/above the threshold; any other non-zero
# means syft or grype failed as a tool, preceded by an AUDIT_TOOL_ERROR: line.
set -euo pipefail

VULN_SCAN_ENV="${VULN_SCAN_ENV:-default}"
VULN_SCAN_FAIL_ON="${VULN_SCAN_FAIL_ON:-high}"
ENV_DIR=".pixi/envs/${VULN_SCAN_ENV}"

# Always sync the env (a no-op when it is current): directory existence does
# not prove a finished install or a match with the lockfile. A failed install
# means the audit could not run, so it must carry the tool-error marker.
rc=0
pixi install -e "$VULN_SCAN_ENV" || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "AUDIT_TOOL_ERROR: pixi install -e ${VULN_SCAN_ENV} rc=${rc}"
  exit "$rc"
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
SBOM="$TMP_DIR/sbom.json"

rc=0
syft scan "dir:${ENV_DIR}" -o "syft-json=${SBOM}" || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "AUDIT_TOOL_ERROR: syft rc=${rc}"
  exit "$rc"
fi

rc=0
grype "sbom:${SBOM}" --config .grype.yaml -o table --fail-on "$VULN_SCAN_FAIL_ON" || rc=$?
case "$rc" in
  0 | 2) exit "$rc" ;;
  *)
    echo "AUDIT_TOOL_ERROR: grype rc=${rc}"
    exit "$rc"
    ;;
esac
