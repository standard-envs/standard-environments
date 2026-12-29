#!/usr/bin/env bash
# One fact about production releases from GitHub Deployments (KTD9), per mode: a release's
# commit or payload, the newest attempt, the database's schema, or a gateway or Terraform apply.
# Usage: last-release.sh sha | payload [<commit|release-id>] | last-payload | newest-payload | billing-digest <commit|commit:release-id:heads> | newest-state | newest-sha | pending-args | schema-sha [<older-commit>] | gateway-sha | gateway-failed | sandbox-gateway-sha | sandbox-gateway-digest | sandbox-gateway-startup-hash | sandbox-gateway-input-hash [<commit>] | sandbox-gateway-input-snapshot [<commit>] | terraform-sha | terraform-failed | sandbox-base-selected [latest|id] | sandbox-base-latest | state <id>
set -euo pipefail

# GitHub API reads use the helper to retry transient network failures (STA-198).
retry_network="$(dirname "${BASH_SOURCE[0]}")/../../scripts/retry_network.sh"
mode="${1:?usage: last-release.sh sha | payload [<commit|release-id>] | last-payload | newest-payload | billing-digest <commit|commit:release-id:heads> | newest-state | newest-sha | pending-args | schema-sha [<older-commit>] | gateway-sha | gateway-failed | sandbox-gateway-sha | sandbox-gateway-digest | sandbox-gateway-startup-hash | sandbox-gateway-input-hash [<commit>] | sandbox-gateway-input-snapshot [<commit>] | terraform-sha | terraform-failed | sandbox-base-selected [latest|id] | sandbox-base-latest | state <id>}"
want="${2:-}"
repo="${GITHUB_REPOSITORY:?set GITHUB_REPOSITORY (owner/name)}"

# Deployment $1's newest status. GitHub writes `inactive` only over a `success`, when a later
# success in the environment retires it, so `inactive` reads as `success`.
# Review (pre-push), shown not a defect: on 2026-11-10 all 2,450 `inactive` statuses in
# production and database-migration-dev sat directly on a `success`, none on a failure.
state_of() {
  local state suffix="" statuses description
  if [[ "${2:-}" == "&task=terraform-release" ]]; then
    # Retirement can hide the success description. Read both from one history.
    statuses="$("$retry_network" gh api --paginate "repos/${repo}/deployments/$1/statuses" \
      | jq -sc 'add')" || return 1
    state="$(jq -r '.[0].state // empty' <<< "$statuses")" || return 1
    description="$(jq -r 'map(select(.state == "success"))[0].description // ""' <<< "$statuses")" || return 1
    [[ "$description" =~ ^gateway-template=([0-9a-f]{64})$ ]] && suffix=":${BASH_REMATCH[1]}"
  else
    state="$("$retry_network" gh api "repos/${repo}/deployments/$1/statuses?per_page=1" \
      --jq '.[0].state // empty')" || return 1
  fi
  [[ "${state}" == inactive ]] && state=success
  echo "${state}${suffix}"
}

# Newest success for environment $1, query $2, commit $3 or release ID $4.
# Returns id:sha with an optional :template_digest for Terraform.
# Review (pre-push), shown not a defect: it checks attempts back to the last success.
# The longest such run on record is 2 releases and 5 migration runs (2026-11-10).
newest_success() {
  local listed deployment state filter='.[]'
  if [[ -n "${4:-}" ]]; then
    filter+=" | select(.payload.pair.release_id == \"$4\")"
  elif [[ "$mode" == payload && -n "${3:-}" ]]; then
    # A newer pair can share the legacy rollback target's public SHA.
    filter+=' | select(.payload.pair == null)'
  fi
  listed="$("$retry_network" gh api --paginate "repos/${repo}/deployments?environment=$1&per_page=100$2" \
    --jq "$filter"' | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    [[ -z "${3:-}" || "${deployment#*:}" == "$3" ]] || continue
    state="$(state_of "${deployment%%:*}" "$2")" || return 1
    if [[ "${state%%:*}" == success ]]; then
      echo "${deployment}${state#success}"
      return 0
    fi
  done
}

# The alembic head $1's own release recorded, successful or not. A 404 is empty
# (nothing recorded); any other read error returns 1.
commit_head() {
  local listed deployment head err
  listed="$("$retry_network" gh api --paginate \
    "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=100" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    [[ "${deployment#*:}" == "$1" ]] || continue
    # stderr goes to a file, not into `head`, so a retry notice never reads as a value;
    # its ::warning lines are replayed below on every path that does not fail.
    err="$(mktemp)"
    if head="$("$retry_network" gh api "repos/${repo}/deployments/${deployment%%:*}" \
      --jq '.payload.alembic_head // empty' 2>"${err}")"; then
      :
    elif grep -q 'HTTP 404' "${err}"; then
      head=""
    else
      # Review note (STA-198), finding shown invalid: any other failure, exhausted retries
      # included, ends here with its error and status 1. A 500 on this read is tested in
      # test_release_helpers_script.py and exhausted retries in test_retry_network.py; the
      # branch is the same for both, so no test joins them.
      cat "${err}" >&2
      rm -f "${err}"
      return 1
    fi
    grep '^::warning' "${err}" >&2 || true
    rm -f "${err}"
    if [[ -n "${head}" ]]; then
      echo "${head}"
      return 0
    fi
  done
}

# Tab-separated alembic head and billing_job of Deployment $1. Either field may be empty.
release_fields() {
  "$retry_network" gh api "repos/${repo}/deployments/$1" \
    --jq '[.payload.alembic_head // "", .payload.billing_job // ""] | join("\t")'
}

# `<id>:<sha>` of the newest successful release that recorded alembic head $1 and names billing_job.
success_with_billing() {
  local listed deployment state fields head job
  listed="$("$retry_network" gh api --paginate \
    "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=100" \
    --jq '.[] | "\(.id):\(.sha)"')" || return 1
  for deployment in ${listed}; do
    state="$(state_of "${deployment%%:*}")" || return 1
    [[ "${state}" == success ]] || continue
    fields="$(release_fields "${deployment%%:*}")" || return 1
    head="${fields%%$'\t'*}"
    job="${fields#*$'\t'}"
    # Review (2026-11-24), shown not a defect: prune may delete this digest.
    # The scan does not read the registry, so a missing image fails the update.
    if [[ "${head}" == "$1" && -n "${job}" ]]; then
      echo "${deployment}"
      return 0
    fi
  done
}

if [[ "${mode}" == pending-args ]]; then
  # `deploy_decide.py pending`'s arguments, one per line, read by Deploy's decision and by
  # Migrate's preflight, which must agree on whether Deploy builds images: the last
  # successful release, and --retry when the newest attempt did not succeed (a rollback
  # can change the VM, then fail on beast).
  self="${BASH_SOURCE[0]}"
  since="$("${self}" sha)"
  state="$("${self}" newest-state)"
  echo "--since=${since}"
  [[ -n "${state}" && "${state}" != success ]] && echo "--retry"
  exit 0
fi

if [[ "${mode}" == newest-payload ]]; then
  "$retry_network" gh api "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=1" \
    --jq '.[0].payload // {}'
  exit 0
fi

if [[ "${mode}" == newest-state || "${mode}" == newest-sha ]]; then
  # The newest deploy.yml attempt, successful or not; empty with none on record.
  newest="$("$retry_network" gh api "repos/${repo}/deployments?environment=production&task=main-vm-release&per_page=1" \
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
  # Migrate's explicit database-migration Deployment in production names the migrated commit.
  # A failed or missing run leaves the database head unknown (STA-245).
  runbook=okf/runbooks/approved-database-migrations.md
  newest="$("$retry_network" gh api "repos/${repo}/deployments?environment=production&task=database-migration&per_page=1" \
    --jq '.[0] // empty | "\(.id):\(.sha)" + (if .payload.private_commit then
      ":\(.payload.release_id):\(.payload.alembic_head)" else "" end)')" || exit 1
  if [[ -z "${newest}" ]]; then
    echo "last-release: no applied migration on record, so the database head is unknown;" \
      "get a migration run to success first ($runbook)" >&2
    exit 1
  fi
  state="$(state_of "${newest%%:*}")" || exit 1
  schema="${newest#*:}"
  migration="${schema%%:*}"
  if [[ "${state}" == queued || "${state}" == pending || "${state}" == in_progress ]]; then
    # Checkout can reset origin/main to the rerun's original SHA. Prove both
    # ancestry and main membership against the freshly fetched ref.
    if [[ "${want}" =~ ^[0-9a-f]{40}$ && "${migration}" =~ ^[0-9a-f]{40}$ && "${want}" != "${migration}" ]] &&
      git fetch --quiet --no-tags --no-recurse-submodules origin refs/heads/main >&2 &&
      git merge-base --is-ancestor "${want}" "${migration}" &&
      git merge-base --is-ancestor "${migration}" FETCH_HEAD; then
      echo "last-release: deferring ${want} to the newer migration ${migration} (${state}) and its Deploy" >&2
      exit 75
    fi
    echo "last-release: the newest migration run (${migration}) is still running (${state});" \
      "the database head is not yet known ($runbook)" >&2
    exit 1
  fi
  if [[ "${state}" != success ]]; then
    echo "last-release: the newest migration run (${migration}) did not succeed, so the" \
      "database head is unknown; get a migration run to success first ($runbook)" >&2
    exit 1
  fi
  # Review finding invalid: the hosted reader stays off until Migrate records
  # both the release ID and effective heads. Earlier migrations are public.
  if [[ "$schema" == *:* && ( "$schema" == *:null:* || "$schema" == *:null || "$schema" == *: ) ]]; then
    echo "last-release: paired migration has no recorded release or effective heads" >&2
    exit 1
  fi
  echo "$schema"
  exit 0
fi

# The newest attempt's commit for task $1 when that attempt did not succeed, so Deploy
# retries it; empty with none, or with a success.
newest_failed() {
  local newest state
  newest="$("$retry_network" gh api "repos/${repo}/deployments?environment=production&task=$1&per_page=1" \
    --jq '.[0] // empty | "\(.id):\(.sha)"')"
  [[ -z "${newest}" ]] && return 0
  state="$(state_of "${newest%%:*}")"
  [[ "${state}" == success ]] || echo "${newest#*:}"
}

if [[ "${mode}" == gateway-failed ]]; then
  # The newest gateway apply's commit when that attempt did not succeed, so Deploy retries it.
  newest_failed gateway-release
  exit 0
fi

if [[ "${mode}" == terraform-sha ]]; then
  # Deploy's terraform job records each apply as task terraform-release; the newest attempt,
  # successful or not, since a failed one may have applied part of a newer commit.
  "$retry_network" gh api "repos/${repo}/deployments?environment=production&task=terraform-release&per_page=1" \
    --jq '.[0].sha // empty'
  exit 0
fi

if [[ "${mode}" == terraform-failed ]]; then
  # The newest Terraform apply's commit when that attempt did not succeed, so a tick
  # applies the roots again instead of skipping the commit as already applied (STA-582).
  newest_failed terraform-release
  exit 0
fi

if [[ "${mode}" == gateway-sha ]]; then
  # Deploy's gateway job records each apply as task gateway-release; empty with none on record.
  # Review finding declined (PR 3039 r4, forgeable records): Deployments write is repository
  # write here, and `sha` trusts the app release baseline the same way; one who could forge
  # this record could push the gateway change itself.
  applied="$(newest_success production "&task=gateway-release")"
  [[ -z "${applied}" ]] || echo "${applied#*:}"
  exit 0
fi

if [[ "${mode}" == sandbox-gateway-sha ]]; then
  # Print the commit from the newest successful sandbox gateway rollout.
  applied="$(newest_success production "&task=sandbox-gateway-release")"
  [[ -z "${applied}" ]] || echo "${applied#*:}"
  exit 0
fi

if [[ "$mode" == sandbox-gateway-input-hash || "$mode" == sandbox-gateway-input-snapshot ]]; then
  # Rollbacks skip Terraform and use its last successful revision.
  override="${SANDBOX_GATEWAY_TEMPLATE:-}"
  managed=""
  if [[ -z "$want" || -z "$override" ]]; then
    applied="$(newest_success production "&task=terraform-release")"
    IFS=: read -r _ revision managed <<< "$applied"
    want="${want:-$revision}"
  fi
  identity=absent
  if [[ -n "$override" ]]; then
    identity="override:$override"
    managed=""
  elif [[ -n "$managed" ]]; then
    identity="managed:$managed"
  fi
  hash=""
  if [[ -n "$want$override" ]]; then
    startup=""
    terraform=""
    if [[ -n "$want" ]]; then
      startup="$(git show "$want:infra/sandboxes/gateway-startup.sh" | sha256sum)"
      terraform="$(git show "$want:infra/sandboxes/gateway.tf" | sha256sum)"
    fi
    hash="$(printf 'startup:%s\nterraform:%s\ntemplate:%s\n' "${startup%% *}" "${terraform%% *}" "$identity" | sha256sum)"
    hash="${hash%% *}"
  fi
  if [[ "$mode" == sandbox-gateway-input-snapshot ]]; then
    jq -cn --arg hash "$hash" --arg digest "$managed" '{startup_hash:$hash, managed_template_digest:$digest}'
  else
    printf '%s' "$hash"
  fi
  exit 0
fi

if [[ "${mode}" == sandbox-gateway-digest || "${mode}" == sandbox-gateway-startup-hash ]]; then
  field=image
  [[ "$mode" == sandbox-gateway-startup-hash ]] && field=startup_hash
  applied="$(newest_success production "&task=sandbox-gateway-release")"
  [[ -z "${applied}" ]] && exit 0
  "$retry_network" gh api "repos/${repo}/deployments/${applied%%:*}" \
    --jq ".payload.${field} // empty"
  exit 0
fi

if [[ "$mode" == sandbox-base-selected || "$mode" == sandbox-base-latest ]]; then
  path="repos/${repo}/deployments?environment=sandbox-base-release"
  if [[ "$mode" == sandbox-base-selected ]]; then
    path+="&task=sandbox-base-selection"
    if [[ "$want" == latest ]]; then
      "$retry_network" gh api "$path&per_page=1" --jq '.[0] // {}'
    elif [[ -n "$want" ]]; then
      "$retry_network" gh api "repos/${repo}/deployments/$want/statuses?per_page=1" \
        --jq '.[0] | select(.state == "success") | .description // empty'
    else
      "$retry_network" gh api --paginate "$path&per_page=100" --jq '.[].payload | @json'
    fi
  else
    latest="$("$retry_network" gh api "$path&task=sandbox-base-release&per_page=1" --jq '.[0] // {}')"
    id="$(jq -r '.id // empty' <<< "$latest")"
    if [[ -n "$id" ]]; then
      status="$("$retry_network" gh api "repos/${repo}/deployments/$id/statuses?per_page=1" --jq '.[0] // {}')"
      jq -c --argjson status "$status" '. + {outcome: (if $status.state == "success"
        then $status.description else ($status.state // "pending") end)}' <<< "$latest"
    else
      echo '{}'
    fi
  fi
  exit 0
fi

# Only deploy.yml's own Deployments carry this task; Actions also makes payload-less
# ones (task "deploy") for every job that names the environment.
if [[ "${mode}" == billing-digest && -z "${want}" ]]; then
  echo "usage: last-release.sh billing-digest <commit|commit:release-id:heads>" >&2
  exit 2
fi
recorded=""
if [[ "$mode" == billing-digest && "$want" == *:*:* ]]; then
  # A public commit can carry several private revisions. Use schema-sha's effective heads.
  recorded="${want##*:}"
  release=""
elif [[ "$mode" == payload && "$want" =~ ^[1-9][0-9]*-[1-9][0-9]*$ ]]; then
  release="$(newest_success production "&task=main-vm-release" "" "$want")"
else
  release="$(newest_success production "&task=main-vm-release${want:+&sha=${want}}" "${want}")"
fi
if [[ "${mode}" == billing-digest ]]; then
  # For a plain SHA the commit's own success wins when it names billing_job. Otherwise the newest
  # same-head success that names one does. `payload` does not do this.
  if [[ -n "${release}" ]]; then
    fields="$(release_fields "${release%%:*}")" || exit 1
    if [[ -z "${fields#*$'\t'}" ]]; then
      recorded="${fields%%$'\t'*}"
      release=""
    fi
  fi
  if [[ -z "${release}" ]]; then
    if [[ -z "${recorded}" ]]; then
      recorded="$(commit_head "${want}")" || exit 1
    fi
    if [[ -n "${recorded}" ]]; then
      release="$(success_with_billing "${recorded}")" || exit 1
    fi
  fi
fi
if [[ -z "${release}" ]]; then
  # No release on record: `sha` answers empty, so the first deploy ships everything.
  [[ "${mode}" == sha ]] && exit 0
  [[ "$mode" == last-payload ]] && { echo '{}'; exit 0; }
  echo "last-release: no successful production release${want:+ for ${want}}" >&2
  exit 1
fi
if [[ "${mode}" == sha ]]; then
  echo "${release#*:}"
else
  payload="$("$retry_network" gh api "repos/${repo}/deployments/${release%%:*}" --jq '.payload')"
  if [[ "$mode" == payload && -n "$want" ]]; then
    jq -e --arg want "$want" --arg sha "${release#*:}" '
      .commit == $sha and (if .pair then .pair.release_id == $want and .pair.public.sha == $sha
        else $sha == $want end)' <<< "$payload" >/dev/null || {
      echo "last-release: select a hosted release by its release ID" >&2
      exit 1
    }
  fi
  echo "$payload"
fi
