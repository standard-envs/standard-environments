#!/usr/bin/env bash
# Boot script for the hosted dev VM (Terraform: infra/control-plane/dev/hosted_vm.tf).
# Idempotent: installs Docker and Caddy, mounts the data disk, writes the env
# files from Secret Manager, and restarts the stack if one has been deployed.
set -euo pipefail

readonly DATA_DEVICE=/dev/disk/by-id/google-ge-data
readonly DATA_ROOT=/mnt/ge-data
readonly RUNTIME_UID=65532
metadata() {
  curl -fsS -H "Metadata-Flavor: Google" \
    "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL --proto '=https' https://download.docker.com/linux/debian/gpg \
    -o /etc/apt/keyrings/docker.asc
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y --no-install-recommends docker-ce docker-ce-cli containerd.io docker-compose-plugin caddy
fi

if ! blkid "${DATA_DEVICE}" >/dev/null; then
  mkfs.ext4 -m 0 -F "${DATA_DEVICE}"
fi
install -d "${DATA_ROOT}"
mountpoint -q "${DATA_ROOT}" || mount -o discard,defaults "${DATA_DEVICE}" "${DATA_ROOT}"
grep -q "${DATA_ROOT}" /etc/fstab \
  || echo "${DATA_DEVICE} ${DATA_ROOT} ext4 discard,defaults,nofail 0 2" >>/etc/fstab
install -d -o "${RUNTIME_UID}" -g "${RUNTIME_UID}" -m 0700 \
  "${DATA_ROOT}/temporal" "${DATA_ROOT}/secrets"
chown "${RUNTIME_UID}:${RUNTIME_UID}" "${DATA_ROOT}"
install -d -o "${RUNTIME_UID}" -g "${RUNTIME_UID}" -m 0700 /run/ge-cloudsql

# The two env files are whole Secret Manager secrets the operator sets.
install -d -m 0700 /etc/ge
for name in control-plane web; do
  umask 077
  gcloud secrets versions access latest --secret="ge-hosted-${name}-env" \
    >"/etc/ge/${name}.env.new"
  mv "/etc/ge/${name}.env.new" "/etc/ge/${name}.env"
done

gcloud auth configure-docker "$(metadata ge-registry-host)" --quiet

install -d /etc/systemd/system/caddy.service.d
printf '[Service]\nEnvironment=GE_HOSTNAME=%s\n' "$(metadata ge-hostname)" \
  >/etc/systemd/system/caddy.service.d/ge.conf
systemctl daemon-reload
if [[ -f /opt/ge/Caddyfile ]]; then
  install -m 0644 /opt/ge/Caddyfile /etc/caddy/Caddyfile
  systemctl restart caddy
fi

if [[ -f /opt/ge/compose.yaml && -f /opt/ge/deploy.env ]]; then
  docker compose -f /opt/ge/compose.yaml --env-file /opt/ge/deploy.env up -d
fi
