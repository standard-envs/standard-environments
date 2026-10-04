#!/usr/bin/env bash
# Refresh the existing host from reviewed main; keep the serving release on setup failure.
set -euo pipefail
export GIT_CONFIG_GLOBAL=/etc/ge/runner-builder/gitconfig
export GIT_SSH_COMMAND='/usr/bin/ssh -F /etc/ge/runner-builder/sshconfig'
export UV_CACHE_DIR=/var/cache/ge-runner-release/uv
export UV_PYTHON_INSTALL_DIR=/opt/ge-runner-python
export UV_CONCURRENT_BUILDS=1 UV_CONCURRENT_INSTALLS=1
current=$(readlink -f /srv/ge-runner-release)
git -C "${current}" fetch --quiet origin main
revision=$(git -C "${current}" rev-parse origin/main)
if [[ "${revision}" == "$(git -C "${current}" rev-parse HEAD)" ]]; then exit 0; fi
state=/var/lib/ge-runner-release
install -d -m 0700 "${state}"
if [[ -f "${state}/failed-revision" ]] && \
   [[ "${revision}" == "$(cat "${state}/failed-revision")" ]]; then exit 0; fi
# A candidate may run before this provisioner lands; never downgrade its config support.
git -C "${current}" cat-file -e "${revision}:infra/runner-builder/release.sh" 2>/dev/null || exit 0
release="/srv/ge-runner-releases/${revision}"
if [[ ! -d "${release}" ]]; then
  git -C "${current}" worktree add --quiet --detach "${release}" "${revision}"
fi
if ! /opt/ge-runner/bin/uv sync --project "${release}" --package ge-orchestrator \
  --frozen --no-dev --python 3.13.12 --quiet; then
  git -C "${current}" worktree remove --force "${release}"
  exit 1
fi
git config --system --get-all safe.directory | grep -Fx "${release}" >/dev/null || \
  git config --system --add safe.directory "${release}"
ln -sfn "${release}" /srv/ge-runner-release.new
mv -Tf /srv/ge-runner-release.new /srv/ge-runner-release
if systemctl restart ge-runner-image-builder; then
  # Restart waits for trust fetch and Temporal readiness; check continued health.
  sleep 10
  if systemctl is-active --quiet ge-runner-image-builder; then
    rm -f "${state}/failed-revision"
    for old in /srv/ge-runner-releases/*; do
      if [[ "${old}" != "${release}" && "${old}" != "${current}" && -f "${old}/.git" ]]; then
        git -C "${release}" worktree remove --force "${old}"
      fi
    done
    echo "runner signer release ${revision} active"
    exit 0
  fi
fi
ln -sfn "${current}" /srv/ge-runner-release.new
mv -Tf /srv/ge-runner-release.new /srv/ge-runner-release
if ! printf '%s\n' "${revision}" >"${state}/failed-revision"; then
  echo "runner signer rejection could not be recorded; continuing rollback" >&2
fi
if ! systemctl restart ge-runner-image-builder; then
  echo "runner signer rollback restart failed" >&2
fi
git -C "${current}" worktree remove --force "${release}"
echo "runner signer release failed; restored previous checkout" >&2
exit 1
