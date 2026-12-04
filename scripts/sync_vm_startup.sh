#!/usr/bin/env bash
# Reruns the selected VM's startup script over IAP SSH when its boot hash changes.
# Usage: sync_vm_startup.sh [--main] <main-instance> <main-zone> <project>
set -euo pipefail

usage="usage: sync_vm_startup.sh [--main] <main-instance> <main-zone> <project>"
target=zero
vm_label=Zero
if [[ "${1:-}" == "--main" ]]; then
  target=main
  vm_label=Main
  shift
fi
main_instance="${1:?${usage}}"
main_zone="${2:?${usage}}"
project="${3:?${usage}}"

# Emit a workflow error annotation and exit 1.
fail() {
  echo "::error title=${vm_label} startup not synced::$1"
  exit 1
}

# Read ge/startup-hash; print nothing when absent, fail on any other gcloud error.
read_applied() {
  python3 - "$instance" "$zone" "$project" <<'PY'
import re, subprocess, sys

inst, zone, proj = sys.argv[1:4]
res = subprocess.run(
    [
        "gcloud", "compute", "instances", "get-guest-attributes", inst,
        "--zone", zone, "--project", proj, "--query-path=ge/startup-hash",
        "--format=value(value)",
    ],
    capture_output=True, text=True, check=False,
)
if res.returncode == 0:
    sys.stdout.write(res.stdout)
    sys.exit(0)
if re.search(r"was not found|NOT_FOUND", res.stderr, re.I):
    sys.exit(0)
sys.stderr.write(res.stderr)
sys.exit(res.returncode)
PY
}

main_items="$(gcloud compute instances describe "$main_instance" --zone "$main_zone" \
  --project "$project" --format=json | jq -c '.metadata.items // []')" \
  || fail "could not read metadata from $main_instance"
if [[ "$target" == main ]]; then
  instance="$main_instance"
  zone="$main_zone"
  target_items="$main_items"
else
  instance="$(jq -er '.[] | select(.key == "ge-zero-instance") | .value // ""' <<<"$main_items")" \
    || fail "$main_instance metadata names no ge-zero-instance"
  if [ -z "$instance" ]; then
    echo "sync-vm-startup: Zero is off (ge-zero-instance is empty); nothing to sync"
    exit 0
  fi
  zone="$(jq -er '.[] | select(.key == "ge-zero-zone") | .value // ""' <<<"$main_items")" \
    || fail "$main_instance metadata names no ge-zero-zone"
  [ -n "$zone" ] || fail "$main_instance metadata has empty ge-zero-zone for $instance"

  target_items="$(gcloud compute instances describe "$instance" --zone "$zone" \
    --project "$project" --format=json | jq -c '.metadata.items // []')" \
    || fail "could not read metadata from $instance"
fi

desired="$(jq -er '.[] | select(.key == "ge-startup-hash") | .value // ""' <<<"$target_items")" \
  || fail "$instance metadata names no ge-startup-hash"
[[ "$desired" =~ ^[0-9a-f]{64}$ ]] || fail "$instance ge-startup-hash is not a sha256: ${desired:-empty}"

applied="$(read_applied)" || fail "could not read ge/startup-hash from $instance"
if [ "$applied" = "$desired" ]; then
  echo "sync-vm-startup: $instance startup is current ($desired)"
  exit 0
fi

echo "sync-vm-startup: rerunning startup on $instance (${applied:-none} -> $desired)"
# Review note (STA-197): no arbitrary SSH timeout cap; Code rule 12 bars caps without a
# recorded incident (same decision as deploy.yml's terraform and gateway jobs).
gcloud compute ssh "$instance" --zone "$zone" --project "$project" \
  --tunnel-through-iap --quiet --ssh-flag=-oBatchMode=yes \
  --command 'sudo google_metadata_script_runner startup' < /dev/null \
  || fail "startup rerun failed on $instance"

applied="$(read_applied)" || fail "could not read ge/startup-hash from $instance after rerun"
if [ "$applied" != "$desired" ]; then
  fail "$instance reported ge/startup-hash=${applied:-none} after rerun; expected $desired"
fi
echo "sync-vm-startup: $instance startup applied ($desired)"
