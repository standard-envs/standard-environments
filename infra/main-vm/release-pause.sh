#!/usr/bin/env bash
# The chain's automatic pause: a failed release opens a `main-vm-pause` Deployment in
# production, which holds merges until the owner marks it inactive (`clear`).
# Usage: release-pause.sh state | pause <commit> <description> [<log url>] | clear
set -euo pipefail

usage="usage: release-pause.sh state | pause <commit> <description> [<log url>] | clear"
mode="${1:?${usage}}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"
readonly TASK=main-vm-pause

# `<id>:<sha>:<state>` of the newest marker, empty with none; errors return 1.
newest() {
  local marker state
  marker="$(gh api "repos/${repo}/deployments?environment=production&task=${TASK}&per_page=1" \
    --jq '.[0] // empty | "\(.id):\(.sha)"')" || return 1
  [[ -n "${marker}" ]] || return 0
  state="$(gh api "repos/${repo}/deployments/${marker%%:*}/statuses?per_page=1" \
    --jq '.[0].state // empty')" || return 1
  echo "${marker}:${state:-none}"
}

# A marker whose status write failed still holds: only `inactive` releases it.
held() { [[ -n "$1" && "${1##*:}" != inactive ]]; }

case "${mode}" in
  state)
    marker="$(newest)"
    if held "${marker}"; then echo paused=true; else echo paused=false; fi
    ;;
  pause)
    commit="${2:-}" description="${3:-}" log_url="${4:-}"
    [[ "${commit}" =~ ^[0-9a-f]{40}$ && -n "${description}" ]] || { echo "${usage}" >&2; exit 2; }
    # GitHub refuses a status description over 140 characters.
    description="${description:0:140}"
    id="$(jq -n --arg ref "${commit}" --arg task "${TASK}" --arg description "${description}" \
      '{ref: $ref, environment: "production", task: $task, auto_merge: false,
        required_contexts: [], description: $description}' \
      | gh api "repos/${repo}/deployments" --input - --jq .id)"
    fields=(-f state=failure -f description="${description}")
    [[ -n "${log_url}" ]] && fields+=(-f log_url="${log_url}")
    gh api "repos/${repo}/deployments/${id}/statuses" "${fields[@]}" >/dev/null
    echo "release-pause: paused after release ${commit} failed"
    ;;
  clear)
    marker="$(newest)"
    if ! held "${marker}"; then
      echo "release-pause: not paused"
      exit 0
    fi
    sha="${marker#*:}"
    gh api "repos/${repo}/deployments/${marker%%:*}/statuses" \
      -f state=inactive -f description="cleared by the owner" >/dev/null
    echo "release-pause: cleared the pause release ${sha%%:*} left"
    ;;
  *)
    echo "${usage}" >&2
    exit 2
    ;;
esac
