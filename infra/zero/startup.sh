#!/usr/bin/env bash
# Install the optional Zero VM; application-owned Cloud SQL IAM runs inside its container.
set -euo pipefail

# Read one non-secret instance attribute from the GCE metadata service.
metadata() {
  curl -fsS -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL --proto '=https' https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
  echo 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable' >/etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y --no-install-recommends docker-ce=5:29.8.0-1~debian.12~bookworm \
    docker-ce-cli=5:29.8.0-1~debian.12~bookworm containerd.io=2.3.5-1~debian.12~bookworm \
    docker-compose-plugin=5.5.1-1~debian.12~bookworm jq
fi
install -d -m 0700 /etc/ge-zero
install -d -m 0755 /var/lib/ge-zero
readonly device=/dev/disk/by-id/google-ge-zero-data
if ! blkid "$device" >/dev/null 2>&1; then mkfs.ext4 -F "$device"; fi
mountpoint -q /var/lib/ge-zero || mount "$device" /var/lib/ge-zero
chown 1000:1000 /var/lib/ge-zero
metadata ge-zero-compose >/etc/ge-zero/compose.yaml
printf 'GE_ZERO_IMAGE=%s\n' "$(metadata ge-zero-image)" >/etc/ge-zero/.env
metadata ge-zero-start >/usr/local/bin/ge-zero-start
chmod 0700 /usr/local/bin/ge-zero-start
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
systemctl daemon-reload
systemctl enable --now --no-block ge-zero.service
