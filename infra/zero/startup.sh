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
readonly project="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
readonly token="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token | jq -r .access_token)"
readonly secret="$(metadata ge-zero-env-secret)"
curl -fsS -H "Authorization: Bearer $token" "https://secretmanager.googleapis.com/v1/projects/$project/secrets/$secret/versions/latest:access" \
  | jq -r .payload.data | base64 --decode >/etc/ge-zero/zero.env.new
chmod 0600 /etc/ge-zero/zero.env.new
mv /etc/ge-zero/zero.env.new /etc/ge-zero/zero.env
metadata ge-zero-compose >/etc/ge-zero/compose.yaml
printf 'GE_ZERO_IMAGE=%s\n' "$(metadata ge-zero-image)" >/etc/ge-zero/.env
printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$(metadata ge-zero-registry)"
docker compose --project-directory /etc/ge-zero pull
cat >/etc/systemd/system/ge-zero.service <<'UNIT'
[Unit]
Description=GE self-hosted Zero read replica
Requires=docker.service
After=docker.service network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/etc/ge-zero
ExecStart=/usr/bin/docker compose up --detach --wait
ExecStop=/usr/bin/docker compose stop
TimeoutStartSec=900
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now ge-zero.service
