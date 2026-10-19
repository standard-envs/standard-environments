#!/usr/bin/env bash
# Moves beast's dataset worker to a release commit: its own worktree, synced from
# the lockfile, then restarted (okf/runbooks/main-vm.md). Usage: release.sh <commit>
set -euo pipefail

commit="${1:?usage: release.sh <commit>}"
if ! [[ "${commit}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "release.sh: not a full commit sha: ${commit}" >&2
  exit 2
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
# The Actions runner is a system service with no login session; lingering keeps the bus here.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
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
