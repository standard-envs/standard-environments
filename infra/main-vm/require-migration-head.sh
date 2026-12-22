#!/usr/bin/env bash
# Refuse a Migrate run unless $MIGRATION_SHA passed CI on main and holds main's migrations:
# main itself, or a commit main has moved past with no migration since. When paired with
# $HOSTED_MIGRATION_SHA, also require it to hold the hosted repository's migrations.
# Usage: require-migration-head.sh (reads MIGRATION_SHA, GITHUB_REPOSITORY, and optional
# HOSTED_MIGRATION_SHA, HOSTED_REPOSITORY, HOSTED_GH_TOKEN)
set -euo pipefail

# Every read goes through the helper, which retries a transient network failure (STA-198).
retry_network="$(dirname "${BASH_SOURCE[0]}")/../../scripts/retry_network.sh"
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
  # guard only verifies hosted_sha still holds private main's migrations and features.
  hosted_repo="repos/${HOSTED_REPOSITORY:?}"
  hosted_token="${HOSTED_GH_TOKEN:?}"
  hosted_main="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/git/ref/heads/main" --jq .object.sha)"
  hosted_schema() {
    local versions features hosted_web
    versions="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/contents/migrations?ref=$1" \
      --jq '.[] | select(.name == "versions") | .sha')" || return 1
    features="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/contents/ge_hosted?ref=$1" \
      --jq '.[] | select(.name == "features.toml") | .sha')" || return 1
    hosted_web="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/contents?ref=$1" \
      --jq '.[] | select(.name == "hosted_web") | .sha')" || return 1
    [ -n "$versions" ] || return 1
    printf '%s %s %s\n' "$versions" "$features" "$hosted_web"
  }
  if [ "$hosted_sha" != "$hosted_main" ]; then
    hosted_status="$(GH_TOKEN="$hosted_token" "$retry_network" gh api "${hosted_repo}/compare/${hosted_sha}...${hosted_main}" --jq .status)"
    if [ "$hosted_status" != ahead ]; then
      echo "hosted ${hosted_sha} is not behind main (${hosted_main}): ${hosted_status}" >&2
      exit 1
    fi
    hosted_ours="$(hosted_schema "$hosted_sha")"
    hosted_mains="$(hosted_schema "$hosted_main")"
    if [ "$hosted_ours" != "$hosted_mains" ]; then
      echo "hosted main (${hosted_main}) has migrations ${hosted_sha} lacks; release a commit that has them" >&2
      exit 1
    fi
    echo "hosted main moved to ${hosted_main} with no migration since ${hosted_sha}; migrating ${hosted_sha}"
  fi
fi
