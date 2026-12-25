#!/usr/bin/env bash
# Sandbox gateway boot script: install Docker, pull the digest from metadata,
# and run the gateway under systemd so exit 0 after SIGUSR1 powers the VM off.
set -euo pipefail

# Docker release key 9DC858229FC7DD38854AE2D88D81803C0EBFCD88, pinned 2026-11-30.
readonly DOCKER_GPG_SHA256=1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570
DOCKER_KEYRING_DIR=${DOCKER_KEYRING_DIR:-/etc/apt/keyrings}

metadata() {
  curl -fsS -H "Metadata-Flavor: Google" \
    "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

install_docker_key() {
  local download="${DOCKER_KEYRING_DIR}/docker.asc.download"
  local target="${DOCKER_KEYRING_DIR}/docker.asc"
  curl -fsSL --proto '=https' https://download.docker.com/linux/debian/gpg \
    -o "$download"
  printf '%s  %s\n' "$DOCKER_GPG_SHA256" "$download" | sha256sum --check || {
    rm -f "$download"
    return 1
  }
  install -m 0644 "$download" "$target"
  rm -f "$download"
}

if ! command -v docker >/dev/null; then
  install -m 0755 -d "$DOCKER_KEYRING_DIR"
  install_docker_key
  echo "deb [arch=amd64 signed-by=${DOCKER_KEYRING_DIR}/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y --no-install-recommends \
    docker-ce=5:29.8.0-1~debian.12~bookworm \
    docker-ce-cli=5:29.8.0-1~debian.12~bookworm \
    containerd.io=2.3.5-1~debian.12~bookworm
fi

image="$(metadata se-gateway-image)"
audience="$(metadata se-gateway-audience)"
outside_port="$(metadata se-gateway-outside-port)"
inside_port="$(metadata se-gateway-inside-port)"
proxy_port="$(metadata se-gateway-proxy-port)"
proxy_ca_secret="$(metadata se-gateway-proxy-ca-secret)"
registry_host="${image%%/*}"

# Stock debian-cloud/debian-12 ships /usr/bin/gcloud (596.0.1 on the probe VM).
gcloud auth configure-docker "${registry_host:?missing registry host in se-gateway-image}" --quiet
docker pull "${image:?missing se-gateway-image}"

umask 077
install -d -m 0700 /etc/se-gateway
printf '%s\n' \
  "GE_SANDBOX_GATEWAY_AUDIENCE=${audience:?missing se-gateway-audience}" \
  "GE_SANDBOX_PROXY_CA_SECRET=${proxy_ca_secret:?missing se-gateway-proxy-ca-secret}" \
  "GE_SANDBOX_GATEWAY_OUTSIDE_PORT=${outside_port:?missing se-gateway-outside-port}" \
  "GE_SANDBOX_GATEWAY_INSIDE_PORT=${inside_port:?missing se-gateway-inside-port}" \
  "GE_SANDBOX_GATEWAY_PROXY_PORT=${proxy_port:?missing se-gateway-proxy-port}" \
  >/etc/se-gateway/gateway.env.new
mv /etc/se-gateway/gateway.env.new /etc/se-gateway/gateway.env

cat >/usr/local/bin/sandbox-gateway-post-stop <<'POST'
#!/usr/bin/env bash
set -euo pipefail
echo "sandbox-gateway post-stop: SERVICE_RESULT=${SERVICE_RESULT:-} EXIT_CODE=${EXIT_CODE:-} EXIT_STATUS=${EXIT_STATUS:-}"
if [[ "${SERVICE_RESULT:-}" == "success" ]]; then
  exec systemctl --no-block poweroff
fi
POST
chmod 0755 /usr/local/bin/sandbox-gateway-post-stop

# No SuccessAction=: on Debian 12, exit 1 powered the VM off at its first restart.
cat >/etc/systemd/system/sandbox-gateway.service <<UNIT
[Unit]
Description=Sandbox gateway container
After=docker.service network-online.target
Requires=docker.service

[Service]
ExecStartPre=-/usr/bin/docker rm -f sandbox-gateway
ExecStart=/usr/bin/docker run --rm --name sandbox-gateway --network host --log-driver=gcplogs --env-file /etc/se-gateway/gateway.env ${image}
ExecStop=-/usr/bin/docker stop sandbox-gateway
ExecStopPost=/usr/local/bin/sandbox-gateway-post-stop
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now sandbox-gateway.service
