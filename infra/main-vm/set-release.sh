#!/usr/bin/env bash
# Writes the main VM's release to gs://<bucket>/release.json and waits for ge-release.sh
# to report that generation. Usage: set-release.sh <instance> <zone> <bucket> <release JSON | none>
set -euo pipefail

usage="usage: set-release.sh <instance> <zone> <bucket> <release JSON | none>"
instance="${1:?${usage}}"
zone="${2:?${usage}}"
bucket="${3:?${usage}}"
release="${4:?${usage}}"
readonly STORAGE="${GE_STORAGE_URL:-https://storage.googleapis.com}"
# 2026-12-22, STA-1345 (Deploy 51092157902): a single apply took 529 s (+32 s poll),
# and a runtime change that restarts ge-release took 690 s including the prior apply.
readonly TIMEOUT="${GE_RELEASE_TIMEOUT_SECONDS:-900}"

attribute() {
  gcloud compute instances get-guest-attributes "${instance}" --zone "${zone}" \
    --query-path="ge/$1" --format='value(value)' 2>/dev/null || true
}

if [[ "${release}" == none ]]; then
  expect=none
else
  expect="$(jq -er '.commit' <<<"${release}")" || { echo "${usage}" >&2; exit 2; }
fi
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
trap 'rm -f "${response}" "${auth}"' EXIT
# From a mode-0600 file, not argv, so the token stays out of `ps`.
printf 'Authorization: Bearer %s\n' "$(gcloud auth print-access-token)" >"${auth}"

# The write carries the generation read here (0: only if absent), so a release written
# meanwhile, from the Mac or the nightly job, is refused rather than replaced.
status="$(curl -sS -o "${response}" -w '%{http_code}' -H @"${auth}" \
  "${STORAGE}/storage/v1/b/${bucket}/o/release.json?fields=generation")"
case "${status}" in
  200) current="$(jq -er .generation "${response}")" ;;
  404) current=0 ;;
  *) echo "set-release: reading gs://${bucket}/release.json answered HTTP ${status}" >&2; exit 1 ;;
esac
status="$(curl -sS -o "${response}" -w '%{http_code}' -H @"${auth}" \
  -H "Content-Type: text/plain" --data-binary "${release}" \
  "${STORAGE}/upload/storage/v1/b/${bucket}/o?uploadType=media&name=release.json&ifGenerationMatch=${current}&fields=generation")"
case "${status}" in
  200) generation="$(jq -er .generation "${response}")" ;;
  412) echo "set-release: another release was written to gs://${bucket} meanwhile; nothing was set" >&2; exit 1 ;;
  *) echo "set-release: writing gs://${bucket}/release.json answered HTTP ${status}" >&2; exit 1 ;;
esac

deadline=$((SECONDS + TIMEOUT))
while ((SECONDS < deadline)); do
  if [[ "$(attribute release-generation)" == "${generation}" ]]; then
    report="$(attribute release)"
    echo "${report}"
    [[ "${report}" == "${expect} healthy" || "${report}" == "none stopped" ]]
    exit
  fi
  sleep "${GE_RELEASE_POLL_SECONDS:-5}"
done
echo "set-release: ${instance} did not report ${expect} within ${TIMEOUT}s" >&2
exit 1
