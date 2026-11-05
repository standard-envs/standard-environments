#!/usr/bin/env bash
# Moves beast's dataset worker to a release commit: its own worktree, synced from
# the lockfile, then restarted (okf/runbooks/main-vm.md). Usage: release.sh <commit>

# Open dataset runs defer the whole release to the unit ge-release-apply (`--apply`);
# GE_RELEASE_FORCE=1 releases now (okf/runbooks/main-vm.md).
set -euo pipefail
# A failed listing inside $(...) must abort the caller, not read as "nothing open".
shopt -s inherit_errexit

# The Actions runner is a system service with no login shell; temporal and uv live here.
export PATH="${PATH}:${HOME}/.local/bin"
state="${GE_RELEASE_STATE:-${HOME}/.local/state/ge}"
pending="${state}/release-pending"
apply_unit=ge-release-apply
# Workflow types a restart must not interrupt. Every other type on the queue is short or
# resumable (RunnerPublicationWorkflow stays open for days).
protected='"DatasetPublishWorkflow","DatasetImagesWorkflow"'

# The worker's own connection settings; the four TLS ones are optional, as in its Settings.
temporal_cli() {
  (
    set -a
    # shellcheck source=/dev/null
    . "${GE_ORCHESTRATOR_ENV:-${HOME}/.config/ge/orchestrator.env}" || exit 1
    set +a
    temporal "$1" "$2" --address "${GE_TEMPORAL__ENDPOINT}" --namespace "${GE_TEMPORAL__NAMESPACE}" \
      ${GE_TEMPORAL__TLS_CA_FILE:+--tls-ca-path "${GE_TEMPORAL__TLS_CA_FILE}"} \
      ${GE_TEMPORAL__TLS_CERT_FILE:+--tls-cert-path "${GE_TEMPORAL__TLS_CERT_FILE}"} \
      ${GE_TEMPORAL__TLS_KEY_FILE:+--tls-key-path "${GE_TEMPORAL__TLS_KEY_FILE}"} \
      ${GE_TEMPORAL__TLS_SERVER_NAME:+--tls-server-name "${GE_TEMPORAL__TLS_SERVER_NAME}"} "${@:3}"
  )
}
# The queue the worker serves, from the same env file the worker reads.
dataset_queue() {
  (
    set -a
    # shellcheck source=/dev/null
    . "${GE_ORCHESTRATOR_ENV:-${HOME}/.config/ge/orchestrator.env}" || exit 1
    printf '%s' "${GE_TEMPORAL__DATASET_TASK_QUEUE:-ge-dataset-publish}"
  )
}
# Whether the apply unit exists, including while systemd holds it for its restart delay.
unit_alive() {
  case "$(systemctl --user is-active "${apply_unit}" || true)" in active | activating | reloading) ;; *) return 1 ;; esac
}
# Ids of the protected workflows now open; a failed listing aborts the script.
in_flight() {
  local listing queue
  command -v temporal >/dev/null || { echo "release.sh: temporal is not on PATH; see okf/runbooks/main-vm.md" >&2; return 1; }
  queue="$(dataset_queue)" || return 1
  listing="$(temporal_cli workflow list -o json --query \
    "TaskQueue=\"${queue}\" AND ExecutionStatus=\"Running\" AND WorkflowType IN (${protected})")" || return 1
  jq -r '.[].execution.workflowId' <<<"${listing}"
}

if [[ "${1:-}" == "--apply" ]]; then
  # Each wait ends when a workflow closes; a failed `result` exits 1, so RestartSec is
  # the backoff and the restarted unit lists again (no sleep: polling is forbidden).
  while :; do
    ids="$(in_flight)"
    if [[ -n "${ids}" ]]; then
      while read -r id; do
        temporal_cli workflow result --workflow-id "${id}" >/dev/null || exit 1
      done <<<"${ids}"
      continue
    fi
    next="$(cat "${pending}" 2>/dev/null || true)"
    [[ -n "${next}" ]] || exit 0
    rc=0
    GE_RELEASE_APPLYING=1 "$0" "${next}" || rc=$?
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
  ids="$(in_flight)" || exit 70
  if [[ -n "${ids}" ]]; then
    [[ -z "${GE_RELEASE_APPLYING:-}" ]] || exit 75
    echo "${commit}" >"${pending}.new"
    mv "${pending}.new" "${pending}"
    # The unit runs a copy: the runner's checkout is rewritten by its next job.
    cp "$0" "${state}/release-apply.sh.new"
    mv "${state}/release-apply.sh.new" "${state}/release-apply.sh"
    if ! unit_alive; then
      systemd-run --user --collect --unit="${apply_unit}" -p Restart=on-failure -p RestartSec=60 \
        -p RestartPreventExitStatus=2 --setenv=HOME="${HOME}" "${state}/release-apply.sh" --apply
    fi
    echo "::notice title=Worker restart deferred::${ids//$'\n'/ } in flight; ${commit} applies when they finish"
    exit 0
  fi
fi
checkout="${GE_CHECKOUT:-${HOME}/Projects/general-environments}"
worktree="${GE_RELEASE_WORKTREE:-${HOME}/ge-release}"

git -C "${checkout}" fetch --quiet origin
if [[ -d "${worktree}" ]]; then
  git -C "${worktree}" checkout --quiet --detach "${commit}"
else
  git -C "${checkout}" worktree add --quiet --detach "${worktree}" "${commit}"
fi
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
restarts="$(systemctl --user show -p NRestarts --value "${unit}")"
sleep "${GE_RELEASE_SETTLE_SECONDS:-30}"
if ! systemctl --user is-active --quiet "${unit}" \
  || [[ "$(systemctl --user show -p NRestarts --value "${unit}")" != "${restarts}" ]]; then
  echo "release.sh: ${unit} did not stay up on ${commit}; see journalctl --user -u ${unit}" >&2
  exit 1
fi
echo "release.sh: ${unit} runs ${commit}"
# The release healer's units, linked from this worktree so each release moves them; a
# rollback to a commit older than them leaves the installed timer as it was.
healer="${worktree}/infra/beast/ge-release-healer"
if [[ -f "${healer}.service" && -f "${healer}.timer" ]]; then
  systemctl --user link "${healer}.service" "${healer}.timer"
  systemctl --user daemon-reload
  systemctl --user enable --now ge-release-healer.timer
elif [[ -L "${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user/ge-release-healer.timer" ]]; then
  # A rollback past the healer stops its timer, whose linked files this commit lacks.
  if systemctl --user is-active --quiet ge-release-healer.timer; then
    systemctl --user stop ge-release-healer.timer
  fi
  systemctl --user disable ge-release-healer.timer ge-release-healer.service
  systemctl --user daemon-reload
fi
# Every step passed, so nothing is pending any more.
rm -f "${pending}"
