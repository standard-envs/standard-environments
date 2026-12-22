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
# The VM's shell parses it inside the SSH command, so it must be a positive whole number of seconds and nothing else.
[[ "${TIMEOUT}" =~ ^[1-9][0-9]*$ ]] \
  || { echo "set-zero-release: GE_ZERO_RELEASE_TIMEOUT_SECONDS must be a positive whole number of seconds" >&2; exit 2; }
readonly STORAGE="${GE_STORAGE_URL:-https://storage.googleapis.com}"
# One-shot deadline for the storage write, so a stalled one cannot keep the stopped agent down.
readonly REQUEST_SECONDS=30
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
# A connect deadline and a 60 s keepalive end a stalled session, while a live lock wait runs its whole length.
on_vm() {
  env -u CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE -u GOOGLE_APPLICATION_CREDENTIALS \
    gcloud compute ssh "${instance}" --zone "${zone}" --tunnel-through-iap --quiet \
    --ssh-flag=-oBatchMode=yes --ssh-flag=-oConnectTimeout=30 \
    --ssh-flag=-oServerAliveInterval=15 --ssh-flag=-oServerAliveCountMax=4 --command "$1" </dev/null
}

# The storage write, ending at its deadline.
request() { curl --max-time "${REQUEST_SECONDS}" "$@"; }

# A command run on the VM under the swap lock, which waits up to TIMEOUT for it and then gives 75.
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
token="$(gcloud auth print-access-token)"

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
# The token goes in as a header file descriptor, so it stays out of `ps`.
jq -cn --arg image "${image}" --arg commit "${commit}" --arg attempt "${attempt}" \
  '{image: $image, commit: $commit, attempt: $attempt}' \
  | request -fsS -o /dev/null -H @<(printf 'Authorization: Bearer %s\n' "${token}") \
    -H 'Content-Type: application/json' --data-binary @- \
    "${STORAGE}/upload/storage/v1/b/${bucket}/o?uploadType=media&name=zero.json"
[[ -z "${stopped}" ]] || start_agent
[[ -n "${reports}" ]] || { echo "set-zero-release: wrote ${image} as attempt ${attempt}; a hand release waits on no report"; exit 0; }

# A failed swap is not ended early: a report may be an earlier attempt's, and the agent retries
# a transient failure, so no report ends the wait early; the deadline or a broken stream does.
want="running ${image} attempt ${attempt}"
GE_RELEASE_WAIT_TOKEN="${token}" "${wait_report[@]}" "${reports}" \
  --timeout "${TIMEOUT}" --text "${want}" \
  || { echo "set-zero-release: ${instance} did not report ${want}" >&2; exit 1; }
