#!/usr/bin/env bash
# Replaces any armed deadline timer with one 20m5s one-shot run of ge-release-healer.service.
set -euo pipefail

# The Actions runner is a system service with no login shell; lingering keeps the bus here.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
timer_unit="ge-release-healer-deadline"
service_unit="ge-release-healer.service"
deadline="20m5s"
systemctl_bin="$(command -v systemctl)"

timer_load="$("${systemctl_bin}" --user show -p LoadState --value "${timer_unit}.timer")"
if [[ "${timer_load}" != "not-found" ]]; then
  timer_active="$("${systemctl_bin}" --user show -p ActiveState --value "${timer_unit}.timer")"
  case "${timer_active}" in
    active | activating | reloading)
      "${systemctl_bin}" --user stop "${timer_unit}.timer"
      ;;
    failed)
      "${systemctl_bin}" --user reset-failed "${timer_unit}.timer"
      ;;
  esac
fi

service_load="$("${systemctl_bin}" --user show -p LoadState --value "${timer_unit}.service")"
if [[ "${service_load}" != "not-found" ]]; then
  service_active="$("${systemctl_bin}" --user show -p ActiveState --value "${timer_unit}.service")"
  case "${service_active}" in
    active | activating | reloading)
      "${systemctl_bin}" --user stop "${timer_unit}.service"
      ;;
    failed)
      "${systemctl_bin}" --user reset-failed "${timer_unit}.service"
      ;;
  esac
fi

# Clears STALL (20m) in scripts/release_healer.py by 5 s; --collect removes the unit after firing.
systemd-run --user --collect --unit="${timer_unit}" \
  --on-active="${deadline}" \
  --setenv=XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR}" \
  "${systemctl_bin}" --user start --no-block "${service_unit}"
