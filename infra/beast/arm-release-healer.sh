#!/usr/bin/env bash
# Replace any pending deadline with one start of ge-release-healer.service.
set -euo pipefail

# The Actions runner has no login shell. Lingering keeps the user bus here.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
systemctl_bin="$(command -v systemctl)"
prefix="ge-release-healer-deadline"

# A stopped timer's paired service can stay loaded until systemd collects it.
attempt=manual
if [[ "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ && "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ ]]; then
  attempt="${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
fi
unit="${prefix}-${attempt}-$(date -u +%s)-$$"

# Exit 5 means a matched timer vanished between expansion and stop.
stop_rc=0
"${systemctl_bin}" --user stop -- "${prefix}-*.timer" || stop_rc=$?
if (( stop_rc != 0 && stop_rc != 5 )); then
  exit "${stop_rc}"
fi

# Allow five seconds beyond STALL in scripts/release_healer.py.
systemd-run --user --collect --unit="${unit}" --on-active=20m5s \
  --setenv=XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
  "${systemctl_bin}" --user start --no-block ge-release-healer.service
