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

jq -cn --arg image "${image}" --arg commit "${commit}" '{image: $image, commit: $commit}' \
  | gcloud storage cp - "gs://${bucket}/zero.json"

# A failed swap is not ended early: its report may be an older release's, and the poller
# retries a digest only for a newer release, so the timeout is the one failure path.
deadline=$((SECONDS + TIMEOUT))
last=""
while ((SECONDS < deadline)); do
  last="$(report)"
  if [[ "${last}" == "running ${image}" ]]; then
    echo "${last}"
    exit 0
  fi
  sleep "${GE_ZERO_RELEASE_POLL_SECONDS:-5}"
done
echo "set-zero-release: ${instance} did not report running ${image} within ${TIMEOUT}s; it last said: ${last:-nothing}" >&2
exit 1
