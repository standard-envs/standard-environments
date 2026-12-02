#!/usr/bin/env bash
# Reruns the Zero VM startup script over IAP SSH when ge-startup-hash moves ahead of ge/startup-hash.
# Usage: sync_vm_startup.sh <main-instance> <main-zone> <project>
set -euo pipefail

usage="usage: sync_vm_startup.sh <main-instance> <main-zone> <project>"
main_instance="${1:?${usage}}"
main_zone="${2:?${usage}}"
project="${3:?${usage}}"

# Emit a workflow error annotation and exit 1.
fail() {
  echo "::error title=Zero startup not synced::$1"
  exit 1
}

# Read the Zero VM's applied ge/startup-hash guest attribute, empty when absent.
read_applied() {
  gcloud compute instances get-guest-attributes "$instance" --zone "$zone" \
    --project "$project" --query-path=ge/startup-hash --format='value(value)' 2>/dev/null || true
}

main_items="$(gcloud compute instances describe "$main_instance" --zone "$main_zone" \
  --project "$project" --format=json | jq -c '.metadata.items // []')" \
  || fail "could not read metadata from $main_instance"
instance="$(jq -er '.[] | select(.key == "ge-zero-instance") | .value // ""' <<<"$main_items")" \
  || fail "$main_instance metadata names no ge-zero-instance"
if [ -z "$instance" ]; then
  echo "sync-vm-startup: Zero is off (ge-zero-instance is empty); nothing to sync"
  exit 0
fi
zone="$(jq -er '.[] | select(.key == "ge-zero-zone") | .value // ""' <<<"$main_items")" \
  || fail "$main_instance metadata names no ge-zero-zone"
[ -n "$zone" ] || fail "$main_instance metadata has empty ge-zero-zone for $instance"

zero_items="$(gcloud compute instances describe "$instance" --zone "$zone" \
  --project "$project" --format=json | jq -c '.metadata.items // []')" \
  || fail "could not read metadata from $instance"
desired="$(jq -er '.[] | select(.key == "ge-startup-hash") | .value // ""' <<<"$zero_items")" \
  || fail "$instance metadata names no ge-startup-hash"
[[ "$desired" =~ ^[0-9a-f]{64}$ ]] || fail "$instance ge-startup-hash is not a sha256: ${desired:-empty}"

applied="$(read_applied)"
if [ "$applied" = "$desired" ]; then
  echo "sync-vm-startup: $instance startup is current ($desired)"
  exit 0
fi

echo "sync-vm-startup: rerunning startup on $instance (${applied:-none} -> $desired)"
gcloud compute ssh "$instance" --zone "$zone" --project "$project" \
  --tunnel-through-iap --quiet --ssh-flag=-oBatchMode=yes \
  --command 'sudo google_metadata_script_runner startup' < /dev/null \
  || fail "startup rerun failed on $instance"

applied="$(read_applied)"
if [ "$applied" != "$desired" ]; then
  fail "$instance reported ge/startup-hash=${applied:-none} after rerun; expected $desired"
fi
echo "sync-vm-startup: $instance startup applied ($desired)"
