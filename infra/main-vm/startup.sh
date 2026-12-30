#!/usr/bin/env bash
# Main VM boot script (infra/control-plane/dev/main_vm.tf), idempotent: Docker, cloudflared,
# the scratch disk, env files and Temporal pairs from Secret Manager, then ge-release.
set -euo pipefail

readonly DATA_DEVICE=/dev/disk/by-id/google-ge-data
readonly DATA_ROOT=/mnt/ge-data
readonly RUNTIME_UID=65532
readonly CLOUDFLARED_VERSION=2026.10.4
readonly CLOUDFLARED_SHA256=3d73cd9f085de5a947fce8a72d0acc34a6a18cb23f369549b1cd0efc51121e98
# Docker release key 9DC858229FC7DD38854AE2D88D81803C0EBFCD88, pinned 2026-11-30.
readonly DOCKER_GPG_SHA256=1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570
DOCKER_KEYRING_DIR=${DOCKER_KEYRING_DIR:-/etc/apt/keyrings}
metadata() {
  curl -fsS -H "Metadata-Flavor: Google" \
    "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}
# Optional metadata returns empty on HTTP 404 and fails on any other error.
metadata_optional() {
  local response status
  response="$(curl -sS -w $'\n%{http_code}' -H "Metadata-Flavor: Google" \
    "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1")" || return 1
  status="${response##*$'\n'}"
  case "$status" in
    200) printf '%s' "${response%$'\n'*}" ;;
    404) ;;
    *)
      echo "startup: metadata $1 answered HTTP $status" >&2
      return 1
      ;;
  esac
}
secret() { gcloud secrets versions access latest --secret="$1"; }

install_docker_key() {
  # Docker's release key is checked before apt trusts it (pen test 2026-11, STA-88).
  local download="${DOCKER_KEYRING_DIR}/docker.asc.download"
  local target="${DOCKER_KEYRING_DIR}/docker.asc"
  curl -fsSL --proto '=https' https://download.docker.com/linux/debian/gpg \
    -o "$download"
  printf '%s  %s\n' "$DOCKER_GPG_SHA256" "$download" \
    | sha256sum --check || {
    rm -f "$download"
    return 1
  }
  install -m 0644 "$download" "$target"
  rm -f "$download"
}

install_runner_trust() {
  # Validate both runner halves before replacing the installed trust files.
  local public=/etc/ge/runner-publications/runner-publication-public.pem
  local private=/etc/ge/runner-admission/runner-admission-private.pem
  install -d -o root -g root -m 0755 "${public%/*}"
  install -d -m 0700 "${private%/*}"
  chown "${RUNTIME_UID}:${RUNTIME_UID}" "${private%/*}"
  if ! secret ge-main-runner-publication-public >"${public}.new" \
    || ! secret ge-main-runner-admission-private >"${private}.new" \
    || ! openssl pkey -pubin -in "${public}.new" -text -noout | grep -q ED25519 \
    || ! openssl pkey -in "${private}.new" -pubout \
      | openssl pkey -pubin -text -noout | grep -q ED25519; then
    rm -f "${public}.new" "${private}.new"
    echo "startup: runner trust unavailable; Compose preserved, release watcher stopped" >&2
    return 1
  fi
  chown root:root "${public}.new"
  chmod 0444 "${public}.new"
  chown "${RUNTIME_UID}:${RUNTIME_UID}" "${private}.new"
  chmod 0600 "${private}.new"
  local had_public=0
  if [[ -f "${public}" ]]; then
    if ! cp -p "${public}" "${public}.previous"; then
      rm -f "${public}.new" "${private}.new" "${public}.previous"
      return 1
    fi
    had_public=1
  fi
  if ! mv "${public}.new" "${public}" || ! mv "${private}.new" "${private}"; then
    if ((had_public)); then
      mv "${public}.previous" "${public}"
    else
      rm -f "${public}"
    fi
    rm -f "${public}.new" "${private}.new"
    return 1
  fi
  rm -f "${public}.previous"
}

# Failed provisioning leaves releases stopped and current containers up; repair and retry boot. Success restarts ge-release at
# generation=0 to overwrite deploy.env.new and repeat Compose pull/up; its healthy record goes, as it omits the env files below.
rm -f /run/ge-startup-ready
if systemctl cat ge-release.service >/dev/null 2>&1; then
  systemctl stop ge-release.service
fi
rm -rf /opt/ge/release.healthy

if ! command -v docker >/dev/null || ! command -v jq >/dev/null || ! command -v nft >/dev/null; then
  install -m 0755 -d "$DOCKER_KEYRING_DIR"
  install_docker_key
  echo "deb [arch=amd64 signed-by=${DOCKER_KEYRING_DIR}/docker.asc] https://download.docker.com/linux/debian bookworm stable" \
    >/etc/apt/sources.list.d/docker.list
  apt-get update
  # Docker's repo floats; each pin was at least 14 days old when chosen. jq and nftables
  # stay unpinned (PR 525 review): Debian's mirrors carry only a package's current
  # version, so a pin would stop boot at its next security update, and bookworm
  # stable changes them for security fixes only, as for nftables on the Temporal server.
  apt-get install -y --no-install-recommends docker-ce=5:29.8.0-1~debian.12~bookworm \
    docker-ce-cli=5:29.8.0-1~debian.12~bookworm containerd.io=2.3.5-1~debian.12~bookworm \
    docker-compose-plugin=5.5.1-1~debian.12~bookworm jq nftables
fi

# Install the June OpenSSL CLI only if absent; preserve base-image security updates.
if ! command -v openssl >/dev/null; then
  apt-get update
  apt-get install -y --no-install-recommends openssl=3.0.20-1~deb12u2
fi

# web (uid 1000) shares the host network: it gets DNS from the metadata server but
# never its token, and the table loads before docker restarts any container.
install -d -m 0700 /etc/ge
cat >/etc/ge/web-egress.nft <<'NFT'
table inet ge_web_egress
delete table inet ge_web_egress
table inet ge_web_egress {
  chain output {
    type filter hook output priority filter; policy accept;
    meta skuid 1000 ip daddr 169.254.169.254 tcp dport != 53 reject with tcp reset
    meta skuid 1000 ip6 daddr fd20:ce::254 tcp dport != 53 reject with tcp reset
  }
}
NFT
cat >/etc/systemd/system/ge-web-egress.service <<'UNIT'
[Unit]
Description=No metadata token for the web container
Before=docker.service

[Service]
Type=oneshot
RemainAfterExit=true
ExecStart=/usr/sbin/nft -f /etc/ge/web-egress.nft

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable ge-web-egress
systemctl restart ge-web-egress

# Cloudflare's own release package, pinned by version and sha256 (KTD8).
# A new package, token or unit leaves this marker until the tunnel restarts onto it, so a
# boot that fails in between still restarts on its rerun; nothing else restarts a running tunnel.
restart_tunnel=/run/ge-cloudflared-restart
if [[ "$(cloudflared --version 2>/dev/null | awk '{ print $3 }')" != "${CLOUDFLARED_VERSION}" ]]; then
  deb="$(mktemp --suffix=.deb)"
  curl -fsSL --proto '=https' -o "${deb}" \
    "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-amd64.deb"
  echo "${CLOUDFLARED_SHA256}  ${deb}" | sha256sum -c -
  # Marked first: dpkg can unpack the new binary and still exit non-zero.
  touch "${restart_tunnel}"
  apt-get install -y "${deb}"
  rm -f "${deb}"
fi

if ! blkid "${DATA_DEVICE}" >/dev/null; then
  mkfs.ext4 -m 0 -F "${DATA_DEVICE}"
fi
install -d "${DATA_ROOT}"
mountpoint -q "${DATA_ROOT}" || mount -o discard,defaults "${DATA_DEVICE}" "${DATA_ROOT}"
grep -q "${DATA_ROOT}" /etc/fstab \
  || echo "${DATA_DEVICE} ${DATA_ROOT} ext4 discard,defaults,nofail 0 2" >>/etc/fstab
chown "${RUNTIME_UID}:${RUNTIME_UID}" "${DATA_ROOT}"

# The two env files are whole Secret Manager secrets the operator sets.
umask 077
install -d -m 0700 /etc/ge
for name in control-plane web; do
  secret "ge-main-${name}-env" >"/etc/ge/${name}.env.new"
  mv "/etc/ge/${name}.env.new" "/etc/ge/${name}.env"
done

install_runner_trust

# One client pair per process, readable only by the containers' uid (KTD3).
tls_prefix="$(metadata ge-temporal-tls-prefix)"
for client in main-api main-worker; do
  dir="/etc/ge/temporal/${client}"
  install -d -o "${RUNTIME_UID}" -g "${RUNTIME_UID}" -m 0500 "${dir}"
  secret "${tls_prefix}-ca-cert" >"${dir}/ca.pem.new"
  # Clients read these once. Rotation ends in a VM restart (temporal-server runbook).
  pair="$(secret "${tls_prefix}-client-${client}")"
  awk '/BEGIN CERTIFICATE/,/END CERTIFICATE/' <<<"${pair}" >"${dir}/client.pem.new"
  awk '/BEGIN PRIVATE KEY/,/END PRIVATE KEY/' <<<"${pair}" >"${dir}/client-key.pem.new"
  if ! cert_public="$(openssl x509 -in "${dir}/client.pem.new" -pubkey -noout)" \
    || ! key_public="$(openssl pkey -in "${dir}/client-key.pem.new" -passin pass: -pubout)" \
    || [[ "${cert_public}" != "${key_public}" ]]; then
    rm -f "${dir}"/{ca,client,client-key}.pem.new
    echo "startup: invalid Temporal credential for ${client}" >&2
    exit 1
  fi
  for file in ca.pem client.pem client-key.pem; do
    chown "${RUNTIME_UID}:${RUNTIME_UID}" "${dir}/${file}.new"
    chmod 0400 "${dir}/${file}.new"
    mv "${dir}/${file}.new" "${dir}/${file}"
  done
done

registry_host="$(metadata ge-registry-host)"
gcloud auth configure-docker "${registry_host:?missing ge-registry-host}" --quiet

# The tunnel's ingress (hostname to 127.0.0.1:3000) lives in Cloudflare with the token.
install -d -m 0700 /etc/cloudflared
if secret ge-main-cloudflared-token >/etc/cloudflared/token.new 2>/dev/null; then
  cmp -s /etc/cloudflared/token.new /etc/cloudflared/token || touch "${restart_tunnel}"
  mv /etc/cloudflared/token.new /etc/cloudflared/token
  cat >/etc/systemd/system/cloudflared.service.new <<'UNIT'
[Unit]
Description=Cloudflare Tunnel to the GE web server
After=network-online.target
Wants=network-online.target

[Service]
DynamicUser=yes
LoadCredential=token:/etc/cloudflared/token
ExecStart=/usr/bin/cloudflared --no-autoupdate tunnel run --token-file ${CREDENTIALS_DIRECTORY}/token
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  unit=/etc/systemd/system/cloudflared.service
  cmp -s "${unit}.new" "${unit}" || touch "${restart_tunnel}"
  mv "${unit}.new" "${unit}"
  tunnel=1
else
  # A failed read leaves an installed token and its running tunnel alone (PR 525
  # review): a Secret Manager blip must not take the site down. To stop the tunnel,
  # revoke its token in Cloudflare, which disconnects it wherever it runs.
  rm -f /etc/cloudflared/token.new
  echo "startup: no readable ge-main-cloudflared-token version; the tunnel is left as it was" >&2
  tunnel=0
fi

# What a release trusts besides its digests, fixed at boot (see ge-release.sh).
install -d -m 0700 /opt/ge
metadata ge-compose >/opt/ge/compose.yaml.new
mv /opt/ge/compose.yaml.new /opt/ge/compose.yaml
project="$(curl -fsS -H "Metadata-Flavor: Google" \
  http://metadata.google.internal/computeMetadata/v1/project/project-id)"
sql="$(metadata ge-cloud-sql-instance)"
temporal="$(metadata ge-temporal-endpoint)"
bucket="$(metadata ge-release-bucket)"
printf '%s\n' "GE_REGISTRY=${registry_host}/${project:?missing project-id}/ge" \
  "GE_CLOUD_SQL_INSTANCE=${sql:?missing ge-cloud-sql-instance}" \
  "GE_TEMPORAL_ENDPOINT=${temporal:?missing ge-temporal-endpoint}" \
  "GE_RELEASE_BUCKET=${bucket:?missing ge-release-bucket}" \
  "GE_SEARCH_V2_BUILD_PROJECT=${project}" \
  "GE_PLUGIN_RUN_PROJECT=${project}" \
  "GE_PLUGIN_RUN_SERVICE_ACCOUNT=$(metadata ge-plugin-run-service-account)" \
  "GE_PLUGIN_RUN_JOB=$(metadata ge-plugin-run-job)" \
  "GE_PLUGIN_RUN_REGION=$(metadata ge-plugin-run-region)" \
  >/etc/ge/release.conf.new
# Write only non-empty optional metadata; unset keys stay absent through deploy.env.
for pair in \
  "GE_SEARCH_V2_BUILD_JOB:ge-search-v2-build-job" \
  "GE_SEARCH_V2_BUILD_REGION:ge-search-v2-build-region" \
  "GE_SANDBOX_PROJECT:ge-sandbox-project" \
  "GE_SANDBOX_SUBNETWORK:ge-sandbox-subnetwork" \
  "GE_SANDBOX_LAUNCHER_ACCOUNT:ge-sandbox-launcher-account" \
  "GE_SANDBOX_GATEWAY_ACCOUNT:ge-sandbox-gateway-account" \
  "GE_SANDBOX_OUTPUTS_BUCKET:ge-sandbox-outputs-bucket" \
  "GE_SANDBOX_VAULT_BUCKET:ge-sandbox-vault-bucket" \
  "GE_SANDBOX_SSH_CA_KEY:ge-sandbox-ssh-ca-key" \
  "GE_SANDBOX_ENVIRONMENT:ge-sandbox-environment" \
  "GE_SANDBOX_GATEWAY_DOMAIN:ge-sandbox-gateway-domain" \
  "GE_SANDBOX_GATEWAY_AUDIENCE:ge-sandbox-gateway-audience" \
  "GE_SANDBOX_GATEWAY_ADDRESS:ge-sandbox-gateway-address" \
  "GE_SANDBOX_EVENTS_SUBSCRIPTION:ge-sandbox-events-subscription" \
  "GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION:ge-sandbox-build-logs-subscription"; do
  value="$(metadata_optional "${pair#*:}")"
  [[ -z "${value}" ]] || printf '%s=%s\n' "${pair%%:*}" "${value}" >>/etc/ge/release.conf.new
done
mv /etc/ge/release.conf.new /etc/ge/release.conf

metadata ge-release-script >/usr/local/bin/ge-release.new
chmod 0755 /usr/local/bin/ge-release.new
mv /usr/local/bin/ge-release.new /usr/local/bin/ge-release
cat >/etc/systemd/system/ge-release.service <<'UNIT'
[Unit]
Description=Apply each GE release written to the release bucket
After=docker.service network-online.target google-startup-scripts.service
Requires=docker.service
ConditionPathExists=/run/ge-startup-ready

[Service]
ExecStart=/usr/local/bin/ge-release
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
if ((tunnel)); then
  systemctl enable cloudflared
  # A restart drops the site (Cloudflare 1033) until the tunnel reconnects.
  if [[ -e "${restart_tunnel}" ]] || ! systemctl is-active --quiet cloudflared; then
    systemctl restart cloudflared
    rm -f "${restart_tunnel}"
  fi
fi
systemctl enable ge-release
# Do not wait on a unit ordered after this startup oneshot.
touch /run/ge-startup-ready
systemctl restart --no-block ge-release
