#!/usr/bin/env bash
# Writes the main VM's release to gs://<bucket>/release.json; Deploy then waits for ge-release.sh to
# publish its report on that generation. Usage: set-release.sh <instance> <zone> <bucket> <release JSON | none>
set -euo pipefail

usage="usage: set-release.sh <instance> <zone> <bucket> <release JSON | none>"
instance="${1:?${usage}}"
zone="${2:?${usage}}"
bucket="${3:?${usage}}"
release="${4:?${usage}}"
readonly STORAGE="${GE_STORAGE_URL:-https://storage.googleapis.com}"
# 600 s ran out on Deploys 49952728899 and 50040086441 (2026-12-17): an apply can wait up to the api and
# worker stop graces (150 s each) besides its pull, and a Deploy that changes compose.yaml still applies twice.
readonly TIMEOUT="${GE_RELEASE_TIMEOUT_SECONDS:-900}"
# The VM's shell parses it inside the SSH command, so it must be a positive whole number of seconds and nothing else.
[[ "${TIMEOUT}" =~ ^[1-9][0-9]*$ ]] \
  || { echo "set-release: GE_RELEASE_TIMEOUT_SECONDS must be a positive whole number of seconds" >&2; exit 2; }
# One-shot deadline for each storage request, so a stalled one cannot keep the stopped agent down.
readonly REQUEST_SECONDS=30
root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# GE_RELEASE_WAIT is split on spaces; the default keeps a checkout path with spaces whole.
wait_report=(uv run --project "${root}" python "${root}/scripts/release_report_wait.py")
[[ -z "${GE_RELEASE_WAIT:-}" ]] || read -r -a wait_report <<<"${GE_RELEASE_WAIT}"

if [[ "${release}" == none ]]; then
  expect=none
else
  expect="$(jq -er '.commit' <<<"${release}")" || { echo "${usage}" >&2; exit 2; }
fi
# Only Deploy (GE_RELEASE_READER=deployer) may read the VM's reports (release_events.tf), so a hand release
# waits on none. The metadata names where they arrive; found before anything is written.
reports=""
if [[ "${GE_RELEASE_READER:-}" == deployer ]]; then
  reports="$(gcloud compute instances describe "${instance}" --zone "${zone}" --format=json \
    | jq -er '.metadata.items[] | select(.key == "ge-release-reports") | .value | select(. != "")')" \
    || { echo "set-release: ${instance} metadata names no ge-release-reports; apply Terraform" >&2; exit 1; }
fi

# One root command on the VM over IAP as the caller's own login; Deploy's deployer has no SSH (deploy.yml).
# A connect deadline and a 60 s keepalive end a stalled session, while a live lock wait runs its whole length.
on_vm() {
  env -u CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE -u GOOGLE_APPLICATION_CREDENTIALS \
    gcloud compute ssh "${instance}" --zone "${zone}" --tunnel-through-iap --quiet \
    --ssh-flag=-oBatchMode=yes --ssh-flag=-oConnectTimeout=30 \
    --ssh-flag=-oServerAliveInterval=15 --ssh-flag=-oServerAliveCountMax=4 --command "$1" </dev/null
}

# Every storage request, ending at its deadline.
request() { curl --max-time "${REQUEST_SECONDS}" "$@"; }

# A command run on the VM under the pass lock, which waits up to TIMEOUT for it and then gives 75.
locked() { on_vm "sudo flock -w ${TIMEOUT} -E 75 /run/ge-release.lock systemctl $1"; }

# Run the agent stopped for the write again; its start pass reads release.json itself. A failed restart
# leaves `stopped` set, so the exit trap tries once more.
start_agent() {
  if locked "restart ge-release"; then
    stopped=""
  else
    echo "set-release: could not restart ge-release on ${instance}; a stopped agent takes no wake" >&2
  fi
}
stopped=""
# The token file is private and removed on exit; never the OS temp folder.
(umask 077 && mkdir -p "${HOME}/.cache/ge-ops")
# A killed run cannot run its trap: clear each file whose owner (the pid in its name)
# is no longer running, and any a day old, since a pid can be reused. The age pass does
# not ask whether the owner is alive (Codex, #728): a run a day old is a hung terminal,
# and telling a reused pid from its owner needs a start time each OS's ps prints its own way.
for left in "${HOME}/.cache/ge-ops"/release.* "${HOME}/.cache/ge-ops"/auth.*; do
  owner="${left##*/}" owner="${owner#*.}"
  [[ "${owner%%.*}" =~ ^[0-9]+$ ]] && kill -0 "${owner%%.*}" 2>/dev/null || rm -f -- "${left}"
done
find "${HOME}/.cache/ge-ops" -mindepth 1 -maxdepth 1 \( -name 'release.*' -o -name 'auth.*' \) \
  -mmin +1440 -exec rm -f {} +
response="$(mktemp "${HOME}/.cache/ge-ops/release.$$.XXXXXX")" auth="$(mktemp "${HOME}/.cache/ge-ops/auth.$$.XXXXXX")"
trap '[[ -z "${stopped}" ]] || start_agent; rm -f "${response}" "${auth}"' EXIT
trap 'exit 1' INT TERM
# From a mode-0600 file, not argv, so the token stays out of `ps`.
printf 'Authorization: Bearer %s\n' "$(gcloud auth print-access-token)" >"${auth}"

# A container holding the VM's account can take the bucket's wake (release_events.tf), so the agent stops,
# after any pass under way, until the write is made; an agent stopped here starts again on any exit.
stopped=1
locked "stop ge-release" || case $? in
  75) stopped=""
    echo "set-release: a pass on ${instance} held /run/ge-release.lock for ${TIMEOUT}s; the write still wakes it" >&2 ;;
  *) echo "set-release: could not stop ge-release on ${instance}; the write still wakes it" >&2 ;;
esac

# The write carries the generation read here (0: only if absent), so a release written
# meanwhile, from the Mac or the nightly job, is refused rather than replaced.
status="$(request -sS -o "${response}" -w '%{http_code}' -H @"${auth}" \
  "${STORAGE}/storage/v1/b/${bucket}/o/release.json?fields=generation")"
case "${status}" in
  200) current="$(jq -er .generation "${response}")" ;;
  404) current=0 ;;
  *) echo "set-release: reading gs://${bucket}/release.json answered HTTP ${status}" >&2; exit 1 ;;
esac
status="$(request -sS -o "${response}" -w '%{http_code}' -H @"${auth}" \
  -H "Content-Type: text/plain" --data-binary "${release}" \
  "${STORAGE}/upload/storage/v1/b/${bucket}/o?uploadType=media&name=release.json&ifGenerationMatch=${current}&fields=generation")"
case "${status}" in
  200) generation="$(jq -er .generation "${response}")" ;;
  412) echo "set-release: another release was written to gs://${bucket} meanwhile; nothing was set" >&2; exit 1 ;;
  *) echo "set-release: writing gs://${bucket}/release.json answered HTTP ${status}" >&2; exit 1 ;;
esac
[[ -z "${stopped}" ]] || start_agent
[[ -n "${reports}" ]] || { echo "set-release: wrote ${expect} as generation ${generation}; a hand release waits on no report"; exit 0; }

report="$(GE_RELEASE_WAIT_TOKEN="$(sed -n 's/^Authorization: Bearer //p' "${auth}")" "${wait_report[@]}" "${reports}" \
  --timeout "${TIMEOUT}" --generation "${generation}")" \
  || { echo "set-release: ${instance} did not report ${expect}" >&2; exit 1; }
echo "${report}"
[[ "${report}" == "${expect} healthy" || "${report}" == "none stopped" ]]
