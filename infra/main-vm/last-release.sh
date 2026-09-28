#!/usr/bin/env bash
# The newest successful production release among GitHub Deployments (KTD9), or
# the one for <commit>. Usage: last-release.sh sha | payload [<commit>]
set -euo pipefail

mode="${1:?usage: last-release.sh sha | payload [<commit>]}"
want="${2:-}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"

# Newest first; only deploy.yml records production Deployments.
for deployment in $(gh api --paginate "repos/${repo}/deployments?environment=production&per_page=100" \
  --jq '.[] | "\(.id):\(.sha)"'); do
  id="${deployment%%:*}"
  sha="${deployment#*:}"
  [[ -z "${want}" || "${sha}" == "${want}" ]] || continue
  state="$(gh api "repos/${repo}/deployments/${id}/statuses?per_page=1" --jq '.[0].state // empty')"
  [[ "${state}" == success ]] || continue
  if [[ "${mode}" == sha ]]; then
    echo "${sha}"
  else
    gh api "repos/${repo}/deployments/${id}" --jq '.payload'
  fi
  exit 0
done
# No release on record: `sha` answers empty, so the first deploy ships everything.
[[ "${mode}" == sha ]] && exit 0
echo "last-release: no successful production release${want:+ for ${want}}" >&2
exit 1
