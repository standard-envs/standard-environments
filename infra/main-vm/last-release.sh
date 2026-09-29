#!/usr/bin/env bash
# The newest successful production release among GitHub Deployments (KTD9), the one for
# <commit>, the newest attempt's state, or the database's Alembic head.
# Usage: last-release.sh sha | payload [<commit>] | newest-state | schema
set -euo pipefail

mode="${1:?usage: last-release.sh sha | payload [<commit>] | newest-state | schema}"
want="${2:-}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"

# `<id>:<sha>` of the newest successful Deployment to $1 (query $2, commit $3 if given),
# reading statuses only until it is found. Substitutions drop errexit: errors return 1.
newest_success() {
  local listed deployment state
  listed="$(gh api --paginate "repos/${repo}/deployments?environment=$1&per_page=100$2" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    [[ -z "${3:-}" || "${deployment#*:}" == "$3" ]] || continue
    state="$(gh api "repos/${repo}/deployments/${deployment%%:*}/statuses?per_page=1" \
      --jq '.[0].state // empty')" || return 1
    if [[ "${state}" == success ]]; then
      echo "${deployment}"
      return 0
    fi
  done
}

if [[ "${mode}" == newest-state ]]; then
  # The newest deploy.yml attempt, successful or not; empty with none on record.
  newest="$(gh api "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=1" \
    --jq '.[0].id // empty')"
  [[ -z "${newest}" ]] && exit 0
  gh api "repos/${repo}/deployments/${newest}/statuses?per_page=1" --jq '.[0].state // empty'
  exit 0
fi

if [[ "${mode}" == schema ]]; then
  # The migrate job's Deployments (Actions makes them); its commit names the head it applied.
  applied="$(newest_success database-migration-dev "")"
  [[ -n "${applied}" ]] || { echo "last-release: no applied migration on record" >&2; exit 1; }
  gh api -H "Accept: application/vnd.github.raw" \
    "repos/${repo}/contents/services/api/src/ge_api/db/schema_revision.py?ref=${applied#*:}" \
    | sed -n 's/^ALEMBIC_HEAD = "\(.*\)"$/\1/p'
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
