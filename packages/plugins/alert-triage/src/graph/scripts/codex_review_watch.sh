#!/usr/bin/env bash
# Wake when both Codex review rows on a PR's summary card stop "Running" for the PR's
# current head, or when Codex posts its usage-limit notice after the head commit.
# Usage: codex_review_watch.sh <owner/repo> <pr-number> (shipped in the alert-triage skill's graph/scripts/)
# polling-allowed: blocking <shell> a babysitting session waits on GitHub, not the app (principal, 2026-11-11: "Polling is for the actual application not for a babysit")
set -u
repo=$1
pr=$2
owner=${repo%%/*}
name=${repo#*/}
# Only Codex's own comments count: anyone can post the marker and finished rows (PR 1773 review).
codex='.author.login == "chatgpt-codex-connector"'
comments_query='query($owner: String!, $repo: String!, $pr_number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $pr_number) {
      comments(last: 100) { nodes { author { login } body createdAt } }
    }
  }
}'
while true; do
  head=$(gh pr view "$pr" -R "$repo" --json headRefOid,state --jq '"\(.headRefOid) \(.state)"' 2>/dev/null)
  sha=${head%% *}
  state=${head##* }
  short=${sha:0:7}
  if [[ -n "$state" && "$state" != "OPEN" ]]; then echo "CODEX_WATCH_STOP pr_state=$state"; exit 0; fi
  # Out of Codex quota after this head was committed: the reviews will not run. Every
  # wording Codex posts (scripts/watch_pr.py's QUOTA_NOTICE_PREFIXES too) names its usage limits.
  pushed=$(gh pr view "$pr" -R "$repo" --json commits --jq '.commits[-1].committedDate' 2>/dev/null)
  quota=$(gh api graphql -F owner="$owner" -F repo="$name" -F pr_number="$pr" -f query="$comments_query" \
    --jq '[.data.repository.pullRequest.comments.nodes[] | select('"$codex"' and (.body | contains("Codex usage limits")))] | last | .createdAt // ""' 2>/dev/null)
  if [[ "$quota" == 20* && -n "$pushed" && "$quota" > "$pushed" ]]; then
    echo "CODEX_QUOTA head=$short at=$quota"
    exit 0
  fi
  body=$(gh api graphql -F owner="$owner" -F repo="$name" -F pr_number="$pr" -f query="$comments_query" \
    --jq '[.data.repository.pullRequest.comments.nodes[] | select('"$codex"' and (.body | contains("codex-pull-request-review-summary")))] | last | .body' 2>/dev/null)
  rows=$(printf '%s\n' "$body" | grep -E '\*\*(Code|Security) Review\*\*')
  if [[ -n "$sha" && $(printf '%s\n' "$rows" | grep -c "\`$short\`") -eq 2 ]] && ! printf '%s\n' "$rows" | grep -q 'Running'; then
    echo "CODEX_DONE head=$short"
    printf '%s\n' "$rows" | sed -E 's/<[^>]*>//g'
    exit 0
  fi
  sleep 60
done
