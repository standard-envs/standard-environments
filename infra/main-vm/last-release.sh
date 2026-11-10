#!/usr/bin/env bash
# The newest successful production release among GitHub Deployments (KTD9), the one for
# <commit>, the newest attempt's state or commit, or the commit whose migrations the database holds.
# Usage: last-release.sh sha | payload [<commit>] | newest-state | newest-sha | schema-sha
set -euo pipefail

mode="${1:?usage: last-release.sh sha | payload [<commit>] | newest-state | newest-sha | schema-sha}"
want="${2:-}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"

# Deployment $1's newest status. GitHub writes `inactive` only over a `success`, when a later
# success in the environment retires it, so `inactive` reads as `success`.
state_of() {
  local state
  state="$(gh api "repos/${repo}/deployments/$1/statuses?per_page=1" \
    --jq '.[0].state // empty')" || return 1
  [[ "${state}" == inactive ]] && state=success
  echo "${state}"
}

# `<id>:<sha>` of the newest successful Deployment to $1 (query $2, commit $3 if given),
# reading statuses only until it is found. Substitutions drop errexit: errors return 1.
newest_success() {
  local listed deployment state
  listed="$(gh api --paginate "repos/${repo}/deployments?environment=$1&per_page=100$2" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    [[ -z "${3:-}" || "${deployment#*:}" == "$3" ]] || continue
    state="$(state_of "${deployment%%:*}")" || return 1
    if [[ "${state}" == success ]]; then
      echo "${deployment}"
      return 0
    fi
  done
}

if [[ "${mode}" == newest-state || "${mode}" == newest-sha ]]; then
  # The newest deploy.yml attempt, successful or not; empty with none on record.
  newest="$(gh api "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=1" \
    --jq '.[0] // empty | "\(.id):\(.sha)"')"
  [[ -z "${newest}" ]] && exit 0
  [[ "${mode}" == newest-sha ]] && { echo "${newest#*:}"; exit 0; }
  state_of "${newest%%:*}"
  exit 0
fi

if [[ "${mode}" == schema-sha ]]; then
  # The migrate job's newest Deployment (Actions makes them); its commit's scripts name the head.
  # A failed run may have committed its upgrade first, so the head is then unknown.
  runbook=okf/runbooks/approved-database-migrations.md
  newest="$(gh api "repos/${repo}/deployments?environment=database-migration-dev&per_page=1" \
    --jq '.[0] // empty | "\(.id):\(.sha)"')"
  [[ -n "${newest}" ]] || { echo "last-release: no applied migration on record" >&2; exit 1; }
  state="$(state_of "${newest%%:*}")"
  if [[ "${state}" != success ]]; then
    echo "last-release: the newest migration run (${newest#*:}) did not succeed, so the" \
      "database head is unknown; get a migration run to success first ($runbook)" >&2
    exit 1
  fi
  echo "${newest#*:}"
  exit 0
fi

# Only deploy.yml's own Deployments carry this task; Actions also makes payload-less
# ones (task "deploy") for every job that names the environment.
release="$(newest_success production "&task=main-vm-release${want:+&sha=${want}}" "${want}")"
if [[ -z "${release}" ]]; then
  # No release on record: `sha` answers empty, so the first deploy ships everything.
  [[ "${mode}" == sha ]] && exit 0
  echo "last-release: no successful production release${want:+ for ${want}}" >&2
  exit 1
fi
if [[ "${mode}" == sha ]]; then
  echo "${release#*:}"
else
  gh api "repos/${repo}/deployments/${release%%:*}" --jq '.payload'
fi
