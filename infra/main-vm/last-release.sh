#!/usr/bin/env bash
# The newest successful production release among GitHub Deployments (KTD9), the one for
# <commit>, or the database's Alembic head. Usage: last-release.sh sha | payload [<commit>] | schema
set -euo pipefail

mode="${1:?usage: last-release.sh sha | payload [<commit>] | schema}"
want="${2:-}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"

# `<id>:<sha>` of each successful Deployment to <environment>, newest first. Substitutions
# drop errexit, so an API error returns 1 here instead of reading as an empty list.
successes() {
  local listed deployment state
  listed="$(gh api --paginate "repos/${repo}/deployments?environment=$1&per_page=100$2" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    state="$(gh api "repos/${repo}/deployments/${deployment%%:*}/statuses?per_page=1" \
      --jq '.[0].state // empty')" || return 1
    [[ "${state}" == success ]] && echo "${deployment}"
  done
  return 0
}

if [[ "${mode}" == schema ]]; then
  # The migrate job's Deployments (Actions makes them); its commit names the head it applied.
  applied="$(successes database-migration-dev "")"
  applied="${applied%%$'\n'*}"
  [[ -n "${applied}" ]] || { echo "last-release: no applied migration on record" >&2; exit 1; }
  gh api -H "Accept: application/vnd.github.raw" \
    "repos/${repo}/contents/services/api/src/ge_api/db/schema_revision.py?ref=${applied#*:}" \
    | sed -n 's/^ALEMBIC_HEAD = "\(.*\)"$/\1/p'
  exit 0
fi

# Only deploy.yml's own Deployments carry this task; Actions also makes payload-less
# ones (task "deploy") for every job that names the environment.
releases="$(successes production "&task=main-vm-release")"
for release in ${releases}; do
  [[ -z "${want}" || "${release#*:}" == "${want}" ]] || continue
  if [[ "${mode}" == sha ]]; then
    echo "${release#*:}"
  else
    gh api "repos/${repo}/deployments/${release%%:*}" --jq '.payload'
  fi
  exit 0
done
# No release on record: `sha` answers empty, so the first deploy ships everything.
[[ "${mode}" == sha ]] && exit 0
echo "last-release: no successful production release${want:+ for ${want}}" >&2
exit 1
