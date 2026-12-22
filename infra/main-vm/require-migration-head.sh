#!/usr/bin/env bash
# Refuse a Migrate run unless $MIGRATION_SHA passed CI on main and holds main's migrations:
# main itself, or a commit main has moved past with no migration since. When paired with
# $HOSTED_MIGRATION_SHA, also require it to hold the hosted repository's migrations.
# Usage: require-migration-head.sh [--hosted-changed <base_sha> <head_sha>]
set -euo pipefail

# Every read goes through the helper, which retries a transient network failure (STA-198).
retry_network="$(dirname "${BASH_SOURCE[0]}")/../../scripts/retry_network.sh"

# Single definition of schema-relevant hosted paths shared by pending and the guard.
HOSTED_SCHEMA_FILTER='[(.files // [])[].filename | select(startswith("migrations/versions/") or . == "ge_hosted/features.toml" or test("^hosted_web/.*/zero/"))] | length'

hosted_compare_has_schema_change() {
  local compare_json="$1"
  local status file_count changed
  status="$(jq -r '.status // empty' <<< "$compare_json")"
  if [ "$status" != ahead ] && [ "$status" != identical ]; then
    return 0
  fi
  file_count="$(jq -r '(.files // []) | length' <<< "$compare_json")"
  if [ "$file_count" -ge 300 ]; then
    return 0
  fi
  changed="$(jq -r "$HOSTED_SCHEMA_FILTER" <<< "$compare_json")"
  [ "$changed" -gt 0 ]
}

if [ "${1:-}" = "--hosted-changed" ]; then
  base_sha="${2:?}"
  head_sha="${3:?}"
  hosted_repo="repos/${HOSTED_REPOSITORY:?}"
  hosted_token="${HOSTED_GH_TOKEN:-${GH_TOKEN:?}}"
  compare_json="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/compare/${base_sha}...${head_sha}")"
  if hosted_compare_has_schema_change "$compare_json"; then
    echo "changed=true"
  else
    echo "changed=false"
  fi
  exit 0
fi

repo="repos/${GITHUB_REPOSITORY:?}"
sha="${MIGRATION_SHA:?}"
current_main="$("$retry_network" gh api "${repo}/git/ref/heads/main" --jq .object.sha)"

# What decides the schema at a commit: the versions tree, whose scripts name the head, and
# Zero's publication list (converged after Alembic; absent before 2026-10-25).
schema() {
  local versions publication
  versions="$("$retry_network" gh api "${repo}/contents/services/api/migrations?ref=$1" \
    --jq '.[] | select(.name == "versions") | .sha')" || return 1
  publication="$("$retry_network" gh api "${repo}/contents/services/zero?ref=$1" \
    --jq '.[] | select(.name == "publication.json") | .sha')" || return 1
  [ -n "$versions" ] || return 1
  printf '%s %s\n' "$versions" "$publication"
}

if [ "$sha" != "$current_main" ]; then
  # A release can name a commit main has moved past (ADR-0028); without a newer migration
  # on main it applies the same head, and a newer one waits for a release that carries it.
  status="$("$retry_network" gh api "${repo}/compare/${sha}...${current_main}" --jq .status)"
  if [ "$status" != ahead ]; then
    echo "${sha} is not behind main (${current_main}): ${status}" >&2
    exit 1
  fi
  ours="$(schema "$sha")"
  mains="$(schema "$current_main")"
  if [ "$ours" != "$mains" ]; then
    echo "main (${current_main}) has migrations ${sha} lacks; release a commit that has them" >&2
    exit 1
  fi
  echo "main moved to ${current_main} with no migration since ${sha}; migrating ${sha}"
fi

conclusion="$("$retry_network" gh api --method GET \
  "${repo}/actions/workflows/ci.yml/runs" \
  -f head_sha="$sha" \
  -f branch=main \
  -f event=push \
  -f per_page=20 \
  | jq -r --arg sha "$sha" '
    .workflow_runs
    | map(select(.head_sha == $sha and .head_branch == "main"
                 and .event == "push" and .status == "completed"))
    | sort_by(.run_started_at) | last | .conclusion // empty')"
if [ "$conclusion" != success ]; then
  echo "CI on ${sha} ended '${conclusion}', not success" >&2
  exit 1
fi

hosted_sha="${HOSTED_MIGRATION_SHA:-}"
if [ -n "$hosted_sha" ]; then
  # Build's recorded pair already qualified hosted_sha on private CI's merged job; this
  # guard only verifies hosted_sha still holds private main's schema-relevant files.
  hosted_repo="repos/${HOSTED_REPOSITORY:?}"
  hosted_token="${HOSTED_GH_TOKEN:?}"
  hosted_main="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/git/ref/heads/main" --jq .object.sha)"
  if [ "$hosted_sha" != "$hosted_main" ]; then
    hosted_compare="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/compare/${hosted_sha}...${hosted_main}")"
    hosted_status="$(jq -r '.status // empty' <<< "$hosted_compare")"
    if [ "$hosted_status" != ahead ]; then
      echo "hosted ${hosted_sha} is not behind main (${hosted_main}): ${hosted_status}" >&2
      exit 1
    fi
    if hosted_compare_has_schema_change "$hosted_compare"; then
      echo "hosted main (${hosted_main}) has migrations ${hosted_sha} lacks; release a commit that has them" >&2
      exit 1
    fi
    echo "hosted main moved to ${hosted_main} with no migration since ${hosted_sha}; migrating ${hosted_sha}"
  fi
fi
