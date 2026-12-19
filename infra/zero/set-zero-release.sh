#!/usr/bin/env bash
# Writes the Zero VM's release to gs://<bucket>/zero.json and waits for ge-zero-release.sh
# to report it running. Usage: set-zero-release.sh <instance> <zone> <bucket> <image> <commit>
set -euo pipefail

usage="usage: set-zero-release.sh <instance> <zone> <bucket> <image> <commit>"
instance="${1:?${usage}}"
zone="${2:?${usage}}"
bucket="${3:?${usage}}"
image="${4:?${usage}}"
commit="${5:?${usage}}"
readonly TIMEOUT="${GE_ZERO_RELEASE_TIMEOUT_SECONDS:-600}"

# The poller's last report, empty while it has written none.
report() {
  gcloud compute instances get-guest-attributes "${instance}" --zone "${zone}" \
    --query-path=ge/zero-release --format='value(value)' 2>/dev/null || true
}

# Each write is its own attempt, so the poller retries a digest that failed for this commit.
attempt="$(date -u +%Y%m%dT%H%M%SZ)-$$"
jq -cn --arg image "${image}" --arg commit "${commit}" --arg attempt "${attempt}" \
  '{image: $image, commit: $commit, attempt: $attempt}' | gcloud storage cp - "gs://${bucket}/zero.json"

# A failed swap is not ended early: its report may be an earlier attempt's, and this attempt
# retries on the next poll, so the timeout is the one failure path.
want="running ${image} attempt ${attempt}"
# Review (2026-12-17), shown invalid: a match read just after the deadline still passes. The VM wrote it, so
# Zero runs the attempt, and refusing it is a new Deploy refusal (CLAUDE.md Code 14); a per-query timeout is
# a cap with no incident on record (Code 12), as in scripts/sync_vm_startup.sh.
deadline=$((SECONDS + TIMEOUT))
last=""
while ((SECONDS < deadline)); do
  last="$(report)"
  if [[ "${last}" == "${want}" ]]; then
    echo "${last}"
    exit 0
  fi
  # Compute Engine allows 10 guest-attribute queries a minute per VM and may drop an
  # attribute being written past that (compute/docs/metadata/manage-guest-attributes).
  sleep "${GE_ZERO_RELEASE_POLL_SECONDS:-10}"
done
echo "set-zero-release: ${instance} did not report ${want} within ${TIMEOUT}s; it last said: ${last:-nothing}" >&2
exit 1
