#!/usr/bin/env bash
# The newest successful production release among GitHub Deployments (KTD9), the one for
# <commit>, the newest attempt's state or commit, the commit whose migrations the database holds,
# or one Deployment's state.
# Usage: last-release.sh sha | payload [<commit>] | billing-digest <commit> | newest-state | newest-sha | schema-sha | state <id>
set -euo pipefail

mode="${1:?usage: last-release.sh sha | payload [<commit>] | billing-digest <commit> | newest-state | newest-sha | schema-sha | state <id>}"
want="${2:-}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"

# Deployment $1's newest status. GitHub writes `inactive` only over a `success`, when a later
# success in the environment retires it, so `inactive` reads as `success`.
# Review (pre-push), shown not a defect: on 2026-11-10 all 2,450 `inactive` statuses in
# production and database-migration-dev sat directly on a `success`, none on a failure.
state_of() {
  local state
  state="$(gh api "repos/${repo}/deployments/$1/statuses?per_page=1" \
    --jq '.[0].state // empty')" || return 1
  [[ "${state}" == inactive ]] && state=success
  echo "${state}"
}

# `<id>:<sha>` of the newest successful Deployment to $1 (query $2, commit $3 if given),
# reading statuses only until it is found. Substitutions drop errexit: errors return 1.
# Review (pre-push), shown not a defect: it reads one status per attempt since the last success;
# the longest such run on record is 2 releases and 5 migration runs (2026-11-10).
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

# The alembic head $1's own release recorded, successful or not. A 404 is empty
# (nothing recorded); any other read error returns 1.
commit_head() {
  local listed deployment head err
  listed="$(gh api --paginate \
    "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=100" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    [[ "${deployment#*:}" == "$1" ]] || continue
    err="$(mktemp)"
    if head="$(gh api "repos/${repo}/deployments/${deployment%%:*}" \
      --jq '.payload.alembic_head // empty' 2>"${err}")"; then
      :
    elif grep -q 'HTTP 404' "${err}"; then
      head=""
    else
      cat "${err}" >&2
      rm -f "${err}"
      return 1
    fi
    rm -f "${err}"
    if [[ -n "${head}" ]]; then
      echo "${head}"
      return 0
    fi
  done
}

# `<id>:<sha>` of the newest successful release whose payload records alembic head $1.
success_with_head() {
  local listed deployment state head
  listed="$(gh api --paginate \
    "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=100" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    state="$(state_of "${deployment%%:*}")" || return 1
    [[ "${state}" == success ]] || continue
    head="$(gh api "repos/${repo}/deployments/${deployment%%:*}" \
      --jq '.payload.alembic_head // empty')" || return 1
    if [[ "${head}" == "$1" ]]; then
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
  # Review (pre-push), shown not a defect: a release goes `inactive` seconds after its `success`,
  # when its job's own Actions-made Deployment succeeds (7692743775, 2026-11-10).
  state_of "${newest%%:*}"
  exit 0
fi

if [[ "${mode}" == state ]]; then
  # Migrate's pending scan reads each Deployment's status here, so the rule above holds for both.
  state_of "${want:?usage: last-release.sh state <deployment id>}"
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
if [[ "${mode}" == billing-digest && -z "${want}" ]]; then
  echo "usage: last-release.sh billing-digest <commit>" >&2
  exit 2
fi
release="$(newest_success production "&task=main-vm-release${want:+&sha=${want}}" "${want}")"
if [[ -z "${release}" && "${mode}" == billing-digest ]]; then
  # A failed release. A later success with the same head has a compatible image.
  # `payload` does not do this: a rollback reads that commit's own release.
  recorded="$(commit_head "${want}")" || exit 1
  if [[ -n "${recorded}" ]]; then
    release="$(success_with_head "${recorded}")" || exit 1
  fi
fi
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
