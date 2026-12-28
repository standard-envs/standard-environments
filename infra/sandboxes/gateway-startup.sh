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

if ! command -v nft >/dev/null; then
  apt-get update
  apt-get install -y --no-install-recommends nftables
fi

# Debian's default nftables unit flushes the host ruleset on restart.
systemctl mask nftables.service

image="$(metadata se-gateway-image)"
audience="$(metadata se-gateway-audience)"
outside_port="$(metadata se-gateway-outside-port)"
inside_port="$(metadata se-gateway-inside-port)"
proxy_port="$(metadata se-gateway-proxy-port)"
proxy_control_port="$(metadata se-gateway-proxy-control-port)"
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
  "GE_SANDBOX_GATEWAY_ROLE=core" \
  "GE_SANDBOX_GATEWAY_PROXY_CONTROL_PORT=${proxy_control_port:?missing se-gateway-proxy-control-port}" \
  >/etc/se-gateway/gateway.env.new
mv /etc/se-gateway/gateway.env.new /etc/se-gateway/gateway.env

printf '%s\n' \
  "GE_SANDBOX_GATEWAY_ROLE=proxy" \
  "GE_SANDBOX_GATEWAY_PROXY_HOST=0.0.0.0" \
  "GE_SANDBOX_GATEWAY_PROXY_PORT=${proxy_port:?missing se-gateway-proxy-port}" \
  "GE_SANDBOX_GATEWAY_PROXY_CONTROL_URL=http://127.0.0.1:${proxy_control_port}" \
  >/etc/se-gateway/proxy.env.new
mv /etc/se-gateway/proxy.env.new /etc/se-gateway/proxy.env

# Enabled units can run before the metadata startup script on reboot.
cat >/usr/local/bin/sandbox-gateway-control-env <<'CONTROL'
#!/usr/bin/env bash
set -euo pipefail
umask 077
file=/run/se-gateway-control.env
if [[ ! -s "$file" ]]; then
  proxy_control_token="$(od -An -N32 -tx1 -v /dev/urandom | tr -d ' \n')"
  printf 'GE_SANDBOX_GATEWAY_PROXY_CONTROL_TOKEN=%s\n' "$proxy_control_token" >"$file.new"
  mv "$file.new" "$file"
fi
CONTROL
chmod 0755 /usr/local/bin/sandbox-gateway-control-env

# Match the proxy UID positively so kernel resets without a socket UID can reach it.
cat >/etc/se-gateway/proxy-egress.nft <<NFT
table inet se_gateway_proxy_egress
delete table inet se_gateway_proxy_egress
table inet se_gateway_proxy_egress {
  chain proxy_output {
    tcp sport ${proxy_port} ct state established ct direction reply ct original proto-dst ${proxy_port} accept
    ip daddr 169.254.169.254 udp dport 53 accept
    ip daddr 169.254.169.254 tcp dport 53 accept
    ip6 daddr fd20:ce::254 udp dport 53 accept
    ip6 daddr fd20:ce::254 tcp dport 53 accept
    ip daddr 127.0.0.1 tcp dport ${proxy_control_port} accept

    ip daddr 169.254.0.0/16 meta l4proto tcp reject with tcp reset
    ip daddr 169.254.0.0/16 reject with icmpx type admin-prohibited
    ip6 daddr { fd20:ce::254, fe80::/10 } meta l4proto tcp reject with tcp reset
    ip6 daddr { fd20:ce::254, fe80::/10 } reject with icmpx type admin-prohibited
    ip daddr 127.0.0.0/8 meta l4proto tcp reject with tcp reset
    ip daddr 127.0.0.0/8 reject with icmpx type admin-prohibited
    ip6 daddr ::1 meta l4proto tcp reject with tcp reset
    ip6 daddr ::1 reject with icmpx type admin-prohibited
    fib daddr type local meta l4proto tcp reject with tcp reset
    fib daddr type local reject with icmpx type admin-prohibited
    ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10 } meta l4proto tcp reject with tcp reset
    ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 100.64.0.0/10 } reject with icmpx type admin-prohibited
    ip6 daddr fc00::/7 meta l4proto tcp reject with tcp reset
    ip6 daddr fc00::/7 reject with icmpx type admin-prohibited
  }
  chain output {
    type filter hook output priority filter; policy accept;
    meta skuid 65533 jump proxy_output
  }
}
NFT

cat >/etc/systemd/system/se-gateway-proxy-firewall.service <<'UNIT'
[Unit]
Description=Restrict sandbox web proxy egress
Before=docker.service sandbox-gateway-proxy.service

[Service]
Type=oneshot
RemainAfterExit=true
ExecStart=/usr/sbin/nft -f /etc/se-gateway/proxy-egress.nft

[Install]
WantedBy=multi-user.target
UNIT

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
ExecStartPre=/usr/local/bin/sandbox-gateway-control-env
ExecStartPre=-/usr/bin/docker rm -f sandbox-gateway
ExecStart=/usr/bin/docker run --rm --name sandbox-gateway --network host --log-driver=gcplogs --user 65532:65532 --cap-drop=ALL --security-opt=no-new-privileges:true --env-file /run/se-gateway-control.env --env-file /etc/se-gateway/gateway.env ${image}
ExecStop=-/usr/bin/docker stop sandbox-gateway
ExecStopPost=/usr/local/bin/sandbox-gateway-post-stop
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

cat >/etc/systemd/system/sandbox-gateway-proxy.service <<UNIT
[Unit]
Description=Sandbox web proxy container
After=docker.service network-online.target se-gateway-proxy-firewall.service sandbox-gateway.service
Requires=docker.service se-gateway-proxy-firewall.service

[Service]
ExecStartPre=/usr/local/bin/sandbox-gateway-control-env
ExecStartPre=-/usr/bin/docker rm -f sandbox-gateway-proxy
ExecStart=/usr/bin/docker run --rm --name sandbox-gateway-proxy --network host --log-driver=gcplogs --user 65533:65533 --cap-drop=ALL --security-opt=no-new-privileges:true --read-only --tmpfs /tmp:rw,nosuid,nodev,noexec,mode=0700,uid=65533,gid=65533 --env-file /run/se-gateway-control.env --env-file /etc/se-gateway/proxy.env ${image}
ExecStop=-/usr/bin/docker stop sandbox-gateway-proxy
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
nft -c -f /etc/se-gateway/proxy-egress.nft
systemctl enable --now se-gateway-proxy-firewall.service sandbox-gateway.service sandbox-gateway-proxy.service
