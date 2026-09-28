#!/usr/bin/env bash
# Sets the main VM's `ge-release` metadata and waits for ge-release.sh to report
# it. Usage: set-release.sh <instance> <zone> <release JSON | none>
set -euo pipefail

usage="usage: set-release.sh <instance> <zone> <release JSON | none>"
instance="${1:?${usage}}"
zone="${2:?${usage}}"
# Metadata reads drop trailing newlines, so the sum is taken without them too.
release="$(printf '%s' "${3:?${usage}}")"
readonly TIMEOUT="${GE_RELEASE_TIMEOUT_SECONDS:-600}"

attribute() {
  gcloud compute instances get-guest-attributes "${instance}" --zone "${zone}" \
    --query-path="ge/$1" --format='value(value)' 2>/dev/null || true
}

if [[ "${release}" == none ]]; then
  expect=none
else
  expect="$(jq -er '.commit' <<<"${release}")"
fi
current="$(gcloud compute instances describe "${instance}" --zone "${zone}" \
  --format=json | jq -r '.metadata.items[]? | select(.key == "ge-release") | .value')"
# The same value again is no change to the watcher; after a failure, a retry key
# (which ge-release.sh ignores) or `none:<time>` makes it one.
standing="$(attribute release)"
retry_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
if [[ "${current}" == "${release}" && "${release}" == none && "${standing}" != "none stopped" ]]; then
  release="none:${retry_at}"
elif [[ "${current}" == "${release}" && "${release}" != none && "${standing}" != "${expect} healthy" ]]; then
  release="$(jq -c --arg at "${retry_at}" '. + {retry: $at}' <<<"${release}")"
fi
sum="$(printf '%s' "${release}" | cksum | cut -d' ' -f1)"
if [[ "${current}" != "${release}" ]]; then
  payload="$(mktemp)"
  trap 'rm -f "${payload}"' EXIT
  printf '%s' "${release}" >"${payload}"
  gcloud compute instances add-metadata "${instance}" --zone "${zone}" \
    --metadata-from-file "ge-release=${payload}"
fi

deadline=$((SECONDS + TIMEOUT))
while ((SECONDS < deadline)); do
  if [[ "$(attribute release-sum)" == "${sum}" ]]; then
    report="$(attribute release)"
    echo "${report}"
    [[ "${report}" == "${expect} healthy" || "${report}" == "none stopped" ]]
    exit
  fi
  sleep "${GE_RELEASE_POLL_SECONDS:-5}"
done
echo "set-release: ${instance} did not report ${expect} within ${TIMEOUT}s" >&2
exit 1
