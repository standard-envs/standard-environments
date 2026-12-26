#!/usr/bin/env bash
# Install the optional Zero VM; application-owned Cloud SQL IAM runs inside its container.
set -euo pipefail

readonly md="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly startup_lock="${GE_ZERO_STARTUP_LOCK_FILE:-/run/ge-zero-startup.lock}"
readonly swap_lock="${GE_ZERO_LOCK_FILE:-/run/ge-zero-swap.lock}"

# Acquire an exclusive advisory lock on open file descriptor $1.
acquire_lock() {
  local fd="$1"
  if command -v flock >/dev/null 2>&1; then
    flock "$fd"
  else
    python3 -c 'import fcntl, sys; fcntl.flock(int(sys.argv[1]), fcntl.LOCK_EX)' "$fd"
  fi
}

# Serialize concurrent boot and SSH reruns so apt and file installs never race.
if [ "${GE_ZERO_STARTUP_LOCKED:-0}" != 1 ] && [ -w "$(dirname "$startup_lock")" ]; then
  exec 8>"$startup_lock"
  acquire_lock 8
  export GE_ZERO_STARTUP_LOCKED=1
fi

# Read one non-secret instance attribute from the GCE metadata service.
# Review (2026-12-17), shown invalid: no request timeout, a cap with no incident on record (CLAUDE.md Code 12, as
# in scripts/sync_vm_startup.sh). A failed read cannot empty an installed file: set -e stops before its mv, and
# the EXIT trap deletes the .new file.
metadata() {
  curl -fsS -H 'Metadata-Flavor: Google' "$md/instance/attributes/$1"
}

if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL --proto '=https' https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc.download
  # Docker release key: 9DC858229FC7DD38854AE2D88D81803C0EBFCD88; review rotations before updating.
  printf '%s  %s\n' 1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570 /etc/apt/keyrings/docker.asc.download | sha256sum --check --status
  install -m 0644 /etc/apt/keyrings/docker.asc.download /etc/apt/keyrings/docker.asc
  rm /etc/apt/keyrings/docker.asc.download
  echo 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable' >/etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y --no-install-recommends docker-ce=5:29.8.0-1~debian.12~bookworm \
    docker-ce-cli=5:29.8.0-1~debian.12~bookworm containerd.io=2.3.5-1~debian.12~bookworm \
    docker-compose-plugin=5.5.1-1~debian.12~bookworm jq nftables
fi
if ! command -v nft >/dev/null && [ ! -x /usr/sbin/nft ]; then
  apt-get update
  apt-get install -y --no-install-recommends nftables
fi
install -d -m 0700 /etc/ge-zero
install -d -m 0755 /var/lib/ge-zero
readonly device=/dev/disk/by-id/google-ge-zero-data
if ! blkid "$device" >/dev/null 2>&1; then mkfs.ext4 -F "$device"; fi
# Docker restores restart-policy containers only after the persistent replica mount is available.
if ! grep -qF "$device /var/lib/ge-zero ext4 defaults 0 2" /etc/fstab; then
  printf '%s /var/lib/ge-zero ext4 defaults 0 2\n' "$device" >>/etc/fstab
fi
install -d -m 0755 /etc/systemd/system/docker.service.d
cat >/etc/systemd/system/docker.service.d/ge-zero-data.conf <<'MOUNT'
[Unit]
RequiresMountsFor=/var/lib/ge-zero
MOUNT
mountpoint -q /var/lib/ge-zero || mount /var/lib/ge-zero
chown 1000:1000 /var/lib/ge-zero
# Capture the target hash before reading files so a mid-run metadata update still triggers a rerun.
startup_hash="$(metadata ge-startup-hash 2>/dev/null || true)"
trap 'rm -f /etc/ge-zero/compose.yaml.new /usr/local/bin/ge-zero-release.new /usr/local/bin/ge-zero-start.new' EXIT
# Hold the swap lock across file installs and release agent restart whenever ge-zero or its agent is active.
ge_zero_active=0
systemctl is-active --quiet ge-zero.service && ge_zero_active=1
swap_locked=0
if [ "$ge_zero_active" -eq 1 ] || systemctl is-active --quiet ge-zero-release.service; then
  exec 9>"$swap_lock"
  acquire_lock 9
  swap_locked=1
fi
metadata ge-zero-compose >/etc/ge-zero/compose.yaml.new
mv /etc/ge-zero/compose.yaml.new /etc/ge-zero/compose.yaml
# The metadata image is only the first-boot default; ge-zero-release.sh keeps .env on the active slot's image.
if [ ! -s /etc/ge-zero/.env ]; then
  default_image="$(metadata ge-zero-image)"
  printf 'GE_ZERO_BLUE_IMAGE=%s\nGE_ZERO_GREEN_IMAGE=%s\n' "$default_image" "$default_image" >/etc/ge-zero/.env
  printf 'blue\n' >/etc/ge-zero/active-slot
fi
metadata ge-zero-release >/usr/local/bin/ge-zero-release.new
chmod 0700 /usr/local/bin/ge-zero-release.new
mv /usr/local/bin/ge-zero-release.new /usr/local/bin/ge-zero-release
metadata ge-zero-start >/usr/local/bin/ge-zero-start.new
chmod 0700 /usr/local/bin/ge-zero-start.new
mv /usr/local/bin/ge-zero-start.new /usr/local/bin/ge-zero-start
cat >/etc/systemd/system/ge-zero.service <<'UNIT'
[Unit]
Description=GE self-hosted Zero read replica
Requires=docker.service
After=docker.service network-online.target
StartLimitIntervalSec=0
[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/etc/ge-zero
ExecStartPre=/usr/bin/mountpoint -q /var/lib/ge-zero
ExecStart=/usr/local/bin/ge-zero-start
Restart=on-failure
RestartSec=30
ExecStop=/usr/bin/docker compose stop
TimeoutStartSec=900
[Install]
WantedBy=multi-user.target
UNIT
cat >/etc/systemd/system/ge-zero-release.service <<'UNIT'
[Unit]
Description=GE Zero image release agent
After=ge-zero.service network-online.target
[Service]
ExecStart=/usr/local/bin/ge-zero-release
Restart=always
RestartSec=30
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now --no-block ge-zero.service ge-zero-release.service
if [ "$ge_zero_active" -eq 1 ]; then
  systemctl restart ge-zero-release.service
else
  systemctl restart --no-block ge-zero-release.service
fi
if [ "$swap_locked" -eq 1 ]; then
  exec 9>&-
fi
if [ -n "$startup_hash" ]; then
  curl -fsS -X PUT -H 'Metadata-Flavor: Google' --data "$startup_hash" \
    "$md/instance/guest-attributes/ge/startup-hash" >/dev/null
else
  echo "startup: ge-startup-hash metadata unavailable; ge/startup-hash not stamped" >&2
fi
