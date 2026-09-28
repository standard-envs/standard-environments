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
  ln -sfn "${checkout}/.env" "${worktree}/.env"
fi
(cd "${worktree}" && uv sync --frozen --quiet)
systemctl --user restart ge-dataset-orchestrator
echo "release.sh: ge-dataset-orchestrator runs ${commit}"
