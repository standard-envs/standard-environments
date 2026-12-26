#!/usr/bin/env bash
# Moves beast's dataset worker to a release commit: its own worktree, synced from
# the lockfile, then restarted (okf/runbooks/main-vm.md). Usage: release.sh <commit>

# Open dataset runs defer the whole release to the unit ge-release-apply (`--apply`);
# GE_RELEASE_FORCE=1 releases now (okf/runbooks/main-vm.md).
set -euo pipefail
# Each substitution below checks its own status. bash 3.2 has no inherit_errexit,
# so a failed read inside $(...) would otherwise continue and look like nothing open.

# The Actions runner is a system service with no login shell; temporal and uv live here.
export PATH="${HOME}/.local/bin:${PATH}"
state="${GE_RELEASE_STATE:-${HOME}/.local/state/ge}"
pending="${state}/release-pending"
apply_unit=ge-release-apply
# Run ids the apply unit has already waited on (passed to the release it starts).
awaited="${GE_RELEASE_AWAITED:-}"
# Workflow types a restart must not interrupt. Every other type on the queue is short or
# resumable (RunnerPublicationWorkflow stays open for days).
protected='"DatasetPublishWorkflow","DatasetImagesWorkflow","DatasetCliRunFollowupWorkflow"'

# One GE_TEMPORAL__ value from the worker's systemd env file (read, never sourced as shell).
env_value() {
  sed -n "s/^GE_TEMPORAL__$1=//p" "${GE_ORCHESTRATOR_ENV:-${HOME}/.config/ge/orchestrator.env}" \
    | tail -n 1 | sed -e "s/^\(['\"]\)\(.*\)\1\$/\2/"
}
# The TLS settings are optional, as in the worker's Settings; endpoint and namespace are not.
temporal_cli() {
  local endpoint namespace ca cert key name
  endpoint="$(env_value ENDPOINT)" || return 1
  namespace="$(env_value NAMESPACE)" || return 1
  ca="$(env_value TLS_CA_FILE)" || return 1
  cert="$(env_value TLS_CERT_FILE)" || return 1
  key="$(env_value TLS_KEY_FILE)" || return 1
  name="$(env_value TLS_SERVER_NAME)" || return 1
  temporal "$1" "$2" --address "${endpoint:?no GE_TEMPORAL__ENDPOINT in the worker env}" \
    --namespace "${namespace:?no GE_TEMPORAL__NAMESPACE in the worker env}" \
    ${ca:+--tls-ca-path "${ca}"} ${cert:+--tls-cert-path "${cert}"} \
    ${key:+--tls-key-path "${key}"} ${name:+--tls-server-name "${name}"} "${@:3}"
}
# Diagnose an older pending commit, including the unit's restart delay.
unit_alive() {
  case "$(systemctl --user is-active "${apply_unit}" || true)" in active | activating | reloading) ;; *) return 1 ;; esac
}
# "workflow-id<TAB>run-id" of each protected run open and not yet waited on; a failed listing aborts.
in_flight() {
  local listing
  command -v temporal >/dev/null || { echo "release.sh: temporal is not on PATH; see okf/runbooks/main-vm.md" >&2; return 1; }
  listing="$(temporal_cli workflow list -o json --query \
    "TaskQueue=\"ge-dataset-publish\" AND ExecutionStatus=\"Running\" AND WorkflowType IN (${protected})")" || return 1
  # Visibility can still list a run that has closed, so a run already waited on is skipped.
  jq -r --arg awaited " ${awaited}" '.[].execution | . as $run
    | select(($awaited | contains(" " + $run.runId + " ")) | not)
    | "\($run.workflowId)\t\($run.runId)"' <<<"${listing}"
}
# The deploy's listing tries 4 times, waiting 2 s and doubling: Deploys 43986114007 and
# 44003231752 (2026-11-17, UTC) each lost a call to a 5 s stall (cause not found). Failure-only.
listing_tries=4 # blind on purpose: the server never saw those calls, and no cause is found
listing_wait=2
# What tailscale sees of the Temporal endpoint; printed once the last try fails.
listing_evidence() {
  local host
  command -v tailscale >/dev/null || return 0
  host="$(env_value ENDPOINT || true)"
  { tailscale status --peers=false; tailscale ping -c 1 "${host%:*}"; } >&2 2>&1 || true
}
# in_flight, tried again on failure with one stderr line per failed try. The apply unit's
# release gets one try (its exit 70 is the unit's retry); a missing temporal gets one too.
in_flight_retried() {
  local try=1 pause="${listing_wait}" err
  [[ -z "${GE_RELEASE_APPLYING:-}" ]] && command -v temporal >/dev/null || { in_flight; return; }
  # fd 3 is this function's stdout, so the listing passes through while stderr is captured.
  until err="$(in_flight 2>&1 >&3)"; do
    echo "release.sh: listing try ${try} of ${listing_tries} failed: ${err//$'\n'/ }" >&2
    if ((try == listing_tries)); then
      listing_evidence
      return 1
    fi
    # polling-allowed: retry <shell>.in_flight_retried failure-only backoff of 2, 4 and 8 s, three retries
    sleep "${pause}"
    pause=$((pause * 2))
    try=$((try + 1))
  done 3>&1
  [[ -z "${err}" ]] || echo "${err}" >&2
}

if [[ "${1:-}" == "--apply" ]]; then
  # Each wait ends when a workflow closes; a `result` error on an open run exits 1, so
  # RestartSec is the backoff and the unit lists again (no sleep: polling is forbidden).
  while :; do
    ids="$(in_flight)" || exit 1
    if [[ -n "${ids}" ]]; then
      while IFS=$'\t' read -r id run; do
        if ! temporal_cli workflow result --workflow-id "${id}" --run-id "${run}" >/dev/null; then
          # `result` also fails for a run that ended failed; only a run still open is an error.
          status="$(temporal_cli workflow describe --workflow-id "${id}" --run-id "${run}" -o json \
            | jq -r '.workflowExecutionInfo.status')" || exit 1
          case "${status}" in
            WORKFLOW_EXECUTION_STATUS_COMPLETED | WORKFLOW_EXECUTION_STATUS_FAILED | WORKFLOW_EXECUTION_STATUS_CANCELED \
              | WORKFLOW_EXECUTION_STATUS_TERMINATED | WORKFLOW_EXECUTION_STATUS_TIMED_OUT \
              | WORKFLOW_EXECUTION_STATUS_CONTINUED_AS_NEW) ;;
            *) exit 1 ;;
          esac
        fi
        awaited+="${run} "
      done <<<"${ids}"
      continue
    fi
    next="$(cat "${pending}" 2>/dev/null || true)"
    [[ -n "${next}" ]] || exit 0
    rc=0
    GE_RELEASE_AWAITED="${awaited}" GE_RELEASE_APPLYING=1 "$0" "${next}" || rc=$?
    # 75: a run opened first; 0: released or superseded, so look for a newer pending.
    # 70: the release's listing failed, so the unit exits 1 and systemd restarts it.
    if [[ "${rc}" == 70 ]]; then exit 1; fi
    [[ "${rc}" == 75 || "${rc}" == 0 ]] || exit 2
  done
fi

commit="${1:?usage: release.sh <commit>}"
if ! [[ "${commit}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "release.sh: not a full commit sha: ${commit}" >&2
  exit 2
fi
# One release at a time, whether from a deploy or from the apply unit.
mkdir -p "${state}"
exec 9>"${state}/release.lock"
flock 9
# The unit applies a pending commit a newer deploy has since replaced or already released.
if [[ -n "${GE_RELEASE_APPLYING:-}" && "$(cat "${pending}" 2>/dev/null)" != "${commit}" ]]; then
  exit 0
fi
# The Actions runner is a system service with no login session; lingering keeps the bus here.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
if [[ -z "${GE_RELEASE_APPLYING:-}" && -s "${pending}" ]] && ! unit_alive; then
  echo "::warning title=Deferred release stranded::$(cat "${pending}") waits with no ${apply_unit}; this release replaces it"
fi
# A run opened after this listing loses seconds to the restart and Temporal retries it.
# The listing trusts Temporal's mTLS peers, who can already start any workflow; FORCE overrides.
if [[ -z "${GE_RELEASE_FORCE:-}" ]]; then
  ids="$(in_flight_retried)" || exit 70
  if [[ -n "${ids}" ]]; then
    [[ -z "${GE_RELEASE_APPLYING:-}" ]] || exit 75
    echo "${commit}" >"${pending}.new"
    mv "${pending}.new" "${pending}"
    # The unit runs a copy: the runner's checkout is rewritten by its next job.
    cp "$0" "${state}/release-apply.sh.new"
    mv "${state}/release-apply.sh.new" "${state}/release-apply.sh"
    # A stopping waiter still owns its name. Restart first under release.lock,
    # which the waiter also takes before it changes the checkout.
    # Review note: Deploy and the deferred unit use the default paths under HOME.
    # GE_RELEASE_STATE, GE_CHECKOUT, GE_RELEASE_WORKTREE and GE_ORCHESTRATOR_ENV
    # isolate script tests. Restarting the shared unit does not pass those overrides.
    if ! restart_error="$(systemctl --user restart "${apply_unit}" 2>&1)" &&
      ! create_error="$(systemd-run --user --collect --unit="${apply_unit}" -p Restart=on-failure -p RestartSec=60 \
        -p RestartPreventExitStatus=2 --setenv=HOME="${HOME}" "${state}/release-apply.sh" --apply 2>&1)"; then
      echo "release.sh: ${commit} still pending. Failed to restart ${apply_unit}: ${restart_error}" >&2
      echo "release.sh: systemd-run failed: ${create_error}" >&2
      exit 1
    fi
    echo "::notice title=Worker restart deferred::$(cut -f1 <<<"${ids}" | tr '\n' ' ')in flight; ${commit} applies when they finish"
    exit 0
  fi
fi
checkout="${GE_CHECKOUT:-${HOME}/Projects/general-environments}"
worktree="${GE_RELEASE_WORKTREE:-${HOME}/ge-release}"

git -C "${checkout}" fetch --quiet origin
# Serialize the release with healer units that use healer.lock.
exec 8>"${state}/healer.lock"
flock -w 240 8
# Retire the old timer before checkout removes the linked unit file.
units="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
timer="${units}/ge-release-healer.timer"
if systemctl --user is-active --quiet ge-release-healer.timer; then
  systemctl --user stop ge-release-healer.timer
fi
if [[ -e "${timer}" || -L "${timer}" || -L "${units}/timers.target.wants/ge-release-healer.timer" ]]; then
  if [[ -e "${timer}" ]]; then
    systemctl --user disable ge-release-healer.timer
  fi
  [[ ! -L "${timer}" ]] || rm -f "${timer}"
  [[ ! -L "${units}/timers.target.wants/ge-release-healer.timer" ]] \
    || rm -f "${units}/timers.target.wants/ge-release-healer.timer"
  systemctl --user daemon-reload
fi
healer_load="$(systemctl --user show -p LoadState --value ge-release-healer.service)"
if [[ "${healer_load}" != not-found ]]; then
  healer_exec="$(systemctl --user show -p ExecStart ge-release-healer.service)"
  case "${healer_exec}" in
    *"path=/usr/bin/flock ; argv[]=/usr/bin/flock ${state}/healer.lock "*) ;;
    *)
      # Review note: stopping the old unit can repeat a repair sent before its marker.
      # A manual start can still race this checkout until the locked unit reloads.
      systemctl --user stop ge-release-healer.service ;;
  esac
fi
if [[ -d "${worktree}" ]]; then
  git -C "${worktree}" checkout --quiet --detach "${commit}"
else
  git -C "${checkout}" worktree add --quiet --detach "${worktree}" "${commit}"
fi
systemctl --user daemon-reload
# A worktree made by hand may lack .env; one written there is kept.
[[ -e "${worktree}/.env" || -L "${worktree}/.env" ]] || ln -s "${checkout}/.env" "${worktree}/.env"
(cd "${worktree}" && uv sync --frozen --quiet)
# The pinned agy and codex the unit's PATH names (ge_core/pinned_clis.toml).
(cd "${worktree}" \
  && uv run --frozen python -m ge_core.pinned_clis install --dest .ge-data/tools/clis/bin --cache "${HOME}/.cache/ge/clis" \
  && uv run --frozen python -m ge_core.pinned_clis check --bindir .ge-data/tools/clis/bin --home-base .ge-data/secrets/cli-homes)
unit=ge-dataset-orchestrator
systemctl --user restart "${unit}"
# restart returns once the Type=simple process spawns; a startup crash shows only as
# Restart=on-failure restarts, so the release waits and checks the unit stayed up.
restarts="$(systemctl --user show -p NRestarts --value "${unit}")" || exit 1
sleep "${GE_RELEASE_SETTLE_SECONDS:-30}"
if ! systemctl --user is-active --quiet "${unit}" \
  || [[ "$(systemctl --user show -p NRestarts --value "${unit}")" != "${restarts}" ]]; then
  echo "release.sh: ${unit} did not stay up on ${commit}; see journalctl --user -u ${unit}" >&2
  exit 1
fi
# The new worker stayed up. A healer failure must not revive an older release.
if [[ -s "${pending}" && "$(cat "${pending}")" != "${commit}" ]]; then
  rm -f "${pending}"
fi
echo "release.sh: ${unit} runs ${commit}"
# Keep the one-shot service available for an explicit repair.
healer="${worktree}/infra/beast/ge-release-healer"
if [[ -f "${healer}.service" ]]; then
  systemctl --user link "${healer}.service"
  systemctl --user daemon-reload
elif [[ -L "${units}/ge-release-healer.service" ]]; then
  if [[ -e "${units}/ge-release-healer.service" ]]; then
    systemctl --user disable ge-release-healer.service
  else
    rm -f "${units}/ge-release-healer.service"
  fi
  systemctl --user daemon-reload
fi
flock -u 8
exec 8>&-
# Every step passed, so nothing is pending any more.
rm -f "${pending}"
