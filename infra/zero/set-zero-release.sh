#!/usr/bin/env bash
# Writes the Zero VM's release to gs://<bucket>/zero.json; Deploy then waits for ge-zero-release.sh to
# publish that it runs it. Usage: set-zero-release.sh <instance> <zone> <bucket> <image> <commit>
set -euo pipefail

usage="usage: set-zero-release.sh <instance> <zone> <bucket> <image> <commit>"
instance="${1:?${usage}}"
zone="${2:?${usage}}"
bucket="${3:?${usage}}"
image="${4:?${usage}}"
commit="${5:?${usage}}"
readonly TIMEOUT="${GE_ZERO_RELEASE_TIMEOUT_SECONDS:-600}"
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# GE_RELEASE_WAIT is split on spaces; the default keeps a checkout path with spaces whole.
wait_report=(uv run --project "${root}" python "${root}/scripts/release_report_wait.py")
[[ -z "${GE_RELEASE_WAIT:-}" ]] || read -r -a wait_report <<<"${GE_RELEASE_WAIT}"

# Only Deploy (GE_RELEASE_READER=deployer) may read the VM's reports (release_events.tf), so a hand release
# waits on none. The metadata names where they arrive; found before anything is written.
reports=""
if [[ "${GE_RELEASE_READER:-}" == deployer ]]; then
  reports="$(gcloud compute instances describe "${instance}" --zone "${zone}" --format=json \
    | jq -er '.metadata.items[] | select(.key == "ge-release-reports") | .value | select(. != "")')" \
    || { echo "set-zero-release: ${instance} metadata names no ge-release-reports; apply Terraform" >&2; exit 1; }
fi

# One root command on the VM over IAP as the caller's own login; Deploy's deployer has no SSH (deploy.yml).
on_vm() {
  env -u CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE -u GOOGLE_APPLICATION_CREDENTIALS \
    gcloud compute ssh "${instance}" --zone "${zone}" --tunnel-through-iap --quiet \
    --ssh-flag=-oBatchMode=yes --command "$1" </dev/null
}

# A command run on the VM under the swap lock, whose wait ends at this script's report deadline with 75.
locked() { on_vm "sudo flock -w ${TIMEOUT} -E 75 /run/ge-zero-swap.lock systemctl $1"; }

# Run the agent stopped for the write again; its start pass reads zero.json. A failed restart leaves `stopped` set
# for the exit trap. The restart is queued, since ge-zero-release starts after ge-zero.service, whose start takes this lock.
start_agent() {
  if locked "restart --no-block ge-zero-release"; then
    stopped=""
  else
    echo "set-zero-release: could not restart ge-zero-release on ${instance}; a stopped agent takes no wake" >&2
  fi
}
stopped=""
trap '[[ -z "${stopped}" ]] || start_agent' EXIT
trap 'exit 1' INT TERM

# A container holding the VM's account can take the bucket's wake (release_events.tf), so the agent stops,
# after any swap under way, until the write is made; an agent stopped here starts again on any exit.
stopped=1
locked "stop ge-zero-release" || case $? in
  75) stopped=""
    echo "set-zero-release: a swap on ${instance} held /run/ge-zero-swap.lock for ${TIMEOUT}s; the write still wakes it" >&2 ;;
  *) echo "set-zero-release: could not stop ge-zero-release on ${instance}; the write still wakes it" >&2 ;;
esac

# Each write is its own attempt, so the agent retries a digest that failed for this commit.
attempt="$(date -u +%Y%m%dT%H%M%SZ)-$$"
jq -cn --arg image "${image}" --arg commit "${commit}" --arg attempt "${attempt}" \
  '{image: $image, commit: $commit, attempt: $attempt}' | gcloud storage cp - "gs://${bucket}/zero.json"
[[ -z "${stopped}" ]] || start_agent
[[ -n "${reports}" ]] || { echo "set-zero-release: wrote ${image} as attempt ${attempt}; a hand release waits on no report"; exit 0; }

# A failed swap is not ended early: a report may be an earlier attempt's, and the agent retries
# a transient failure, so no report ends the wait early; the deadline or a broken stream does.
want="running ${image} attempt ${attempt}"
GE_RELEASE_WAIT_TOKEN="$(gcloud auth print-access-token)" "${wait_report[@]}" "${reports}" \
  --timeout "${TIMEOUT}" --text "${want}" \
  || { echo "set-zero-release: ${instance} did not report ${want} within ${TIMEOUT}s" >&2; exit 1; }
