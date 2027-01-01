#!/usr/bin/env bash
# Install the signer on the existing Temporal VM; never provision another VM or Docker daemon.
set -euo pipefail
[[ ${EUID} -eq 0 ]] || { echo 'run as root on the existing Temporal VM' >&2; exit 1; }
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
config=/etc/ge/runner-builder
cache=/var/cache/ge-runner-release
releases=/srv/ge-runner-releases
install -d -m 0700 "${cache}"
# Serialize shared setup, activation, rollback and pruning across attended installs.
exec 9>"${cache}/provision.lock"
flock 9
unit=/etc/systemd/system/ge-runner-image-builder.service
backup="${cache}/signer-unit.previous"
snapshot="${cache}/signer-rollback"

# Delete the record before the unit copy it names.
finish_activation() {
  rm -f "${snapshot}"
  rm -f "${backup}"
}

# Replay the recorded release link, unit file, activity and unit symlinks. Each step repeats
# safely; a kill or a failed step other than the restart keeps the record for the next run.
restore_signer() {
  [[ -f "${snapshot}" ]] || return 0
  local record entry path now= current=
  record=()
  # Not mapfile: bash 3.2, the macOS bash the provision tests run it with, lacks it.
  while IFS= read -r entry || [[ -n "${entry}" ]]; do record+=("${entry}"); done <"${snapshot}"
  local link=${record[0]} file=${record[1]} activity=${record[2]} invocation=${record[3]}
  # What the install changed: where the release link points and which process runs now.
  current=$(readlink -f /srv/ge-runner-release) || current=
  if [[ "${activity}" == active ]]; then
    now=$(systemctl show -p InvocationID --value ge-runner-image-builder) || now=
  fi
  if [[ -n "${link}" ]]; then
    ln -sfn "${link}" /srv/ge-runner-release.new
    mv -Tf /srv/ge-runner-release.new /srv/ge-runner-release
  else
    rm -f /srv/ge-runner-release /srv/ge-runner-release.new
  fi
  # Stop and disable only a unit file, since disable removes every link to it. A mask, a dangling
  # link or nothing there means no candidate was installed or a replay put the prior unit back.
  if [[ -f "${unit}" ]]; then
    # With no link to restart from, stop a process the install started (a new InvocationID). An
    # unread ID keeps it running, as a failed is-active query does, so a serving signer stays up.
    if [[ "${activity}" == inactive || ( -z "${link}" && -n "${now}" && -n "${invocation}" &&
          "${now}" != "${invocation}" ) ]]; then
      systemctl stop ge-runner-image-builder
    fi
    systemctl disable ge-runner-image-builder
  fi
  rm -f "${unit}"
  if [[ "${file}" == present ]]; then
    cp -P -p "${backup}" "${unit}"
  fi
  # Recreate the recorded symlinks directly, never through enable, so runtime and alias links
  # come back as they were.
  for entry in "${record[@]:4}"; do
    path=${entry%% *}
    mkdir -p "${path%/*}"
    ln -sfn "${entry#* }" "${path}"
  done
  systemctl daemon-reload
  # A restart needs the recorded release link, and runs only when the install moved that link or
  # replaced the process (another or unread InvocationID), so an untouched signer keeps serving.
  if [[ "${activity}" == active && -n "${link}" ]] &&
     [[ "${current}" != "${link}" || -z "${now}" || "${now}" != "${invocation}" ]]; then
    systemctl restart ge-runner-image-builder || echo "runner signer rollback restart failed" >&2
  fi
  finish_activation
  echo "runner signer restored previous configuration" >&2
}

# Finish an interrupted install's rollback before setup, prepare included.
restore_signer
id ge-runner-builder >/dev/null 2>&1 || \
  useradd --system --home /var/lib/ge-runner-builder --shell /usr/sbin/nologin ge-runner-builder
install -d -m 0750 -o root -g ge-runner-builder "${config}"
install -d -m 0755 /opt/ge-runner/bin /opt/ge-runner-python "${releases}"
if ! command -v git >/dev/null; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y -qq git ca-certificates
fi
for name in ge harbor; do
  if [[ ! -f "${config}/${name}-read-only" ]]; then
    ssh-keygen -q -t ed25519 -N '' -C "ge-dev-temporal runner ${name} read-only" \
      -f "${config}/${name}-read-only"
  fi
  chown ge-runner-builder:ge-runner-builder "${config}/${name}-read-only"
  chmod 0600 "${config}/${name}-read-only"
done
python3 - "${config}/known_hosts" <<'PY'
import json
import sys
import urllib.request

with urllib.request.urlopen("https://api.github.com/meta", timeout=20) as response:
    keys = json.load(response)["ssh_keys"]
with open(sys.argv[1], "w") as output:
    output.writelines("github.com " + key + "\n" for key in keys)
PY
cat >"${config}/sshconfig" <<EOF
Host ge-runner-ge ge-runner-harbor
  HostName github.com
  User git
  IdentitiesOnly yes
  StrictHostKeyChecking yes
  UserKnownHostsFile ${config}/known_hosts
Host ge-runner-ge
  IdentityFile ${config}/ge-read-only
Host ge-runner-harbor
  IdentityFile ${config}/harbor-read-only
EOF
cat >"${config}/gitconfig" <<'EOF'
[url "git@ge-runner-harbor:standard-envs/harbor-patches"]
    insteadOf = https://github.com/standard-envs/harbor-patches
    insteadOf = https://github.com/davidbzyk/harbor-patches
EOF
chmod 0640 "${config}/sshconfig" "${config}/gitconfig" "${config}/known_hosts"
chown root:ge-runner-builder "${config}/sshconfig" "${config}/gitconfig" "${config}/known_hosts"
if [[ ${1:-} == prepare ]]; then
  echo "Register ${config}/{ge,harbor}-read-only.pub as read-only GitHub deploy keys."
  exit 0
fi
for legacy in ge-runner-release.timer ge-runner-release.service; do
  if systemctl cat "${legacy}" >/dev/null 2>&1; then
    systemctl disable --now "${legacy}"
  fi
  rm -f "/etc/systemd/system/${legacy}"
done
systemctl daemon-reload
: "${RELEASE:?set RELEASE to the reviewed Git checkout on this VM}"
test -f /etc/ge/runner-builder.env
test -f "${config}/tls/runner-builder-key.pem"
export GIT_CONFIG_GLOBAL="${config}/gitconfig"
export GIT_SSH_COMMAND="/usr/bin/ssh -F ${config}/sshconfig"
export UV_CACHE_DIR="${cache}/uv" UV_PYTHON_INSTALL_DIR=/opt/ge-runner-python
export UV_CONCURRENT_BUILDS=1 UV_CONCURRENT_INSTALLS=1
revision=$(git -C "${RELEASE}" rev-parse HEAD)
source=/srv/ge-runner-source.git
# Non-secret root-owned checkout and environment remain readable by the service.
umask 022
if [[ ! -d "${source}" ]]; then
  git clone --bare --quiet "${RELEASE}" "${source}"
fi
git -C "${source}" fetch --quiet "${RELEASE}" "${revision}"
git -C "${source}" remote set-url origin git@ge-runner-ge:standard-envs/standard-environments.git
git -C "${source}" config remote.origin.fetch '+refs/heads/main:refs/remotes/origin/main'
RELEASE="${releases}/${revision}"
if [[ ! -d "${RELEASE}" ]]; then
  git -C "${source}" worktree add --quiet --detach "${RELEASE}" "${revision}"
fi
# Repair earlier restrictive installs without following links out of these trees.
chmod -R a+rX,go-w "${source}" "${RELEASE}" "${UV_PYTHON_INSTALL_DIR}"
curl -fsSL --max-time 120 -o "${cache}/uv.tgz" \
  https://github.com/astral-sh/uv/releases/download/0.13.5/uv-x86_64-unknown-linux-gnu.tar.gz
echo "f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f  ${cache}/uv.tgz" | sha256sum -c --quiet -
tar -xzf "${cache}/uv.tgz" -C "${cache}" uv-x86_64-unknown-linux-gnu/uv
install -m 0755 "${cache}/uv-x86_64-unknown-linux-gnu/uv" /opt/ge-runner/bin/uv
/opt/ge-runner/bin/uv sync --project "${RELEASE}" --package ge-orchestrator \
  --frozen --no-dev --python "$(cat "${RELEASE}/.python-version")" --compile-bytecode --quiet
# Reuse the reviewed runner recipe pins, installing only the client and registry inspector.
eval "$(sed -n 's/^ARG \(DOCKER_CLI_.*\|BUILDX_.*\)=/\1=/p' "${RELEASE}/images/batch-runner/Dockerfile")"
curl -fsSL --max-time 120 -o "${cache}/docker.tgz" \
  "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz"
echo "${DOCKER_CLI_SHA256}  ${cache}/docker.tgz" | sha256sum -c --quiet -
tar -xzf "${cache}/docker.tgz" -C "${cache}" docker/docker
install -m 0755 "${cache}/docker/docker" /usr/local/bin/docker
install -d -m 0755 /usr/local/lib/docker/cli-plugins
curl -fsSL --max-time 120 -o "${cache}/buildx" \
  "https://github.com/docker/buildx/releases/download/${BUILDX_VERSION}/buildx-${BUILDX_VERSION}.linux-amd64"
echo "${BUILDX_SHA256}  ${cache}/buildx" | sha256sum -c --quiet -
install -m 0755 "${cache}/buildx" /usr/local/lib/docker/cli-plugins/docker-buildx
# Precompile the workspace sources: the signer cannot write bytecode here, and compiling
# ge_api on every start outran systemd's start deadline (2026-10-07).
"${RELEASE}/.venv/bin/python" -m compileall -q "${RELEASE}"/services/*/src "${RELEASE}"/packages/*/src >/dev/null
chmod -R a+rX,go-w "${RELEASE}"/services/*/src "${RELEASE}"/packages/*/src
git config --system --add safe.directory "${RELEASE}"
git config --system --add safe.directory "$(git -C "${RELEASE}" rev-parse --absolute-git-dir)"
previous_release=
if [[ -L /srv/ge-runner-release ]]; then
  previous_release=$(readlink -f /srv/ge-runner-release)
fi
prior_file=absent prior_activity=inactive prior_invocation=
# A mask (a link to /dev/null) or a dangling link counts as the unit and is copied as that link.
if [[ -e "${unit}" || -L "${unit}" ]]; then
  # A killed cleanup can leave a symlinked backup, which cp would write through.
  rm -f "${backup}"
  cp -P -p "${unit}" "${backup}"
  prior_file=present
  # Exit 3 also covers activating and auto-restart, recorded as stopped so the replay does not
  # restart a crash-looping release that would only fail again.
  status=0
  systemctl is-active --quiet ge-runner-image-builder || status=$?
  if (( status != 3 && status != 4 )); then
    prior_activity=active
    prior_invocation=$(systemctl show -p InvocationID --value ge-runner-image-builder) ||
      prior_invocation=
  fi
fi
{
  printf '%s\n' "${previous_release}" "${prior_file}" "${prior_activity}" "${prior_invocation}"
  # Every persistent and runtime link to the unit (wants, requires, alias) but the unit itself.
  find /etc/systemd/system /run/systemd/system -type l ! -path "${unit}" \
    \( -lname ge-runner-image-builder.service -o -lname '*/ge-runner-image-builder.service' \) \
    -printf '%p %l\n'
} >"${snapshot}.new"
# Publish the whole record by rename, under provision.lock, before the first link or unit change.
mv -f "${snapshot}.new" "${snapshot}"
trap 'echo "runner signer provision failed; restoring previous configuration" >&2; restore_signer' EXIT
# Bash runs these traps once a blocking systemctl call returns; a KILL meanwhile keeps the record.
trap 'exit 1' HUP INT TERM
ln -sfn "${RELEASE}" /srv/ge-runner-release.new
mv -Tf /srv/ge-runner-release.new /srv/ge-runner-release
install -m 0644 "${here}/ge-runner-image-builder.service" "${unit}"
systemctl daemon-reload
systemctl enable ge-runner-image-builder
systemctl restart ge-runner-image-builder
finish_activation
trap - EXIT HUP INT TERM
if worktrees=$(git -C "${source}" worktree list --porcelain); then
  while IFS= read -r entry; do
    [[ "${entry}" == "worktree "* ]] || continue
    checkout="${entry#worktree }"
    [[ "${previous_release}" != "${RELEASE}" &&
       "${checkout}" =~ ^"${releases}"/[0-9a-f]{40}$ &&
       "${checkout}" != "${RELEASE}" && "${checkout}" != "${previous_release}" &&
       "${checkout}" != "${source}" && ! -L "${checkout}" && ! -L "${releases}" ]] || continue
    if ! git -C "${source}" worktree remove --force -- "${checkout}"; then
      echo "runner signer activated; worktree cleanup failed: ${checkout}" >&2
    fi
  done <<< "${worktrees}"
else
  echo 'runner signer activated; worktree cleanup failed: registry unavailable' >&2
fi
if ! /opt/ge-runner/bin/uv cache prune; then
  echo 'runner signer activated; uv cache prune failed' >&2
fi
echo 'runner signer installed on the existing Temporal VM'
