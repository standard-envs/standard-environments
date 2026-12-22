#!/usr/bin/env bash
# Install or upgrade the Temporal server on its VM; run as root from this directory.
# Idempotent: a second run with nothing changed reports "no changes".
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
: "${INSTANCE_CONNECTION_NAME:?set INSTANCE_CONNECTION_NAME (project:region:instance)}"
: "${DATABASE_USER:?set DATABASE_USER (the Temporal IAM database user)}"
: "${TAILSCALE_SECRET:?set TAILSCALE_SECRET (Secret Manager id of the tailnet auth key)}"
: "${TLS_SECRET_PREFIX:?set TLS_SECRET_PREFIX (Secret Manager prefix that tls.sh init filled)}"
NAMESPACE="${NAMESPACE:-ge-dev}"
RETENTION="${RETENTION:-720h}"

bin=/opt/temporal/bin
cache=/var/cache/temporal-provision
changes=0
changed() { changes=$((changes + 1)); echo "changed: $*"; }

release() { python3 -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))[sys.argv[2]][sys.argv[3]])' "${here}/release.toml" "$1" "$2"; }

# Download an artifact into the cache, refusing it unless its sha256 matches the pin.
fetch() {
  local name="$1" url sha dest
  url="$(release "${name}" url)"
  sha="$(release "${name}" sha256)"
  dest="${cache}/${sha}-$(basename "${url}")"
  if [[ ! -f "${dest}" ]]; then
    curl -fsSL -o "${dest}.part" "${url}"
    if ! echo "${sha}  ${dest}.part" | sha256sum -c --quiet -; then
      rm -f "${dest}.part"
      echo "refusing ${name}: sha256 does not match release.toml" >&2
      exit 3
    fi
    mv "${dest}.part" "${dest}"
  fi
  echo "${dest}"
}

# Copy a file into place only when its content differs.
place() {
  local source="$1" target="$2" mode="$3"
  if ! cmp -s "${source}" "${target}" 2>/dev/null; then
    mkdir -p "$(dirname "${target}")"
    install -m "${mode}" "${source}" "${target}"
    changed "${target}"
  fi
}

# Files applied together, including the tools used to provision Temporal.
start_files() {
  case "$1" in
    temporal) printf '%s\n' "${bin}/cloud-sql-proxy" "${bin}/temporal-server" "${bin}/ui-server" \
      "${bin}/temporal" "${bin}/temporal-sql-tool" \
      /etc/temporal/instance.env /etc/temporal/config/production.yaml /etc/temporal/config/dynamicconfig.yaml \
      /etc/temporal-ui/config/production.yaml "${tls}/ca.pem" "${tls}/server.pem" "${tls}/server-key.pem" \
      /etc/systemd/system/{cloud-sql-proxy,temporal-server,temporal-ui}.service ;;
    firewall) printf '%s\n' /etc/temporal/tailnet.nft /etc/systemd/system/tailnet-firewall.service ;;
    tailscaled) printf '%s\n' "${bin}/tailscale" "${bin}/tailscaled" /etc/systemd/system/tailscaled.service ;;
  esac
}
# True when a group's start files differ from those at its last start, as after a run
# cut short before the restart.
unapplied() { [[ "$(start_files "$1" | xargs sha256sum | sha256sum)" != "$(cat "${cache}/$1.applied" 2>/dev/null)" ]]; }
# Record that the group now runs what is on disk.
applied() { start_files "$1" | xargs sha256sum | sha256sum >"${cache}/$1.applied"; }

install_from_tarball() {
  local name="$1" member="$2" archive work
  archive="$(fetch "${name}")" || exit 3
  work="$(mktemp -d)"
  tar -xzf "${archive}" -C "${work}"
  place "$(find "${work}" -name "${member}" -type f | head -1)" "${bin}/${member}" 0755
  rm -rf "${work}"
}

id temporal >/dev/null 2>&1 || { useradd --system --home /var/lib/temporal --shell /usr/sbin/nologin temporal; changed "user temporal"; }
id ge-cloud-sql-proxy >/dev/null 2>&1 || { useradd --system --home /var/lib/ge-cloud-sql-proxy --shell /usr/sbin/nologin ge-cloud-sql-proxy; changed "user ge-cloud-sql-proxy"; }
install -d -m 0755 "${bin}" /etc/temporal/config /etc/temporal-ui/config
install -d -m 0700 "${cache}"

install_from_tarball temporal_server temporal-server
install_from_tarball temporal_server temporal-sql-tool
install_from_tarball temporal_ui ui-server
install_from_tarball temporal_cli temporal
proxy="$(fetch cloud_sql_proxy)" || exit 3
place "${proxy}" "${bin}/cloud-sql-proxy" 0755
install_from_tarball tailscale tailscale
install_from_tarball tailscale tailscaled
if ! command -v nft >/dev/null; then
  apt-get update -qq >/dev/null
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nftables >/dev/null
  changed "nftables"
fi

# The frontend refuses clients without a certificate from this CA, so it cannot start without them.
tls=/etc/temporal/tls
install -d -m 0750 -o temporal -g temporal "${tls}"
secret_file() {
  local secret="$1" target="$2" mode="$3" fetched
  fetched="$(mktemp)"
  if ! gcloud secrets versions access latest --secret "${secret}" >"${fetched}" 2>/dev/null; then
    rm -f "${fetched}"
    echo "no version in ${secret}; run infra/temporal/tls.sh init first" >&2
    exit 6
  fi
  if ! cmp -s "${fetched}" "${target}" 2>/dev/null; then
    install -m "${mode}" -o temporal -g temporal "${fetched}" "${target}"
    changed "${target}"
  fi
  rm -f "${fetched}"
}
secret_file "${TLS_SECRET_PREFIX}-ca-cert" "${tls}/ca.pem" 0444
secret_file "${TLS_SECRET_PREFIX}-server-cert" "${tls}/server.pem" 0444
secret_file "${TLS_SECRET_PREFIX}-server-key" "${tls}/server-key.pem" 0400

rendered="$(mktemp)"
python3 -c 'import sys; print(open(sys.argv[1]).read().replace("${DATABASE_USER}", sys.argv[2]), end="")' \
  "${here}/config.yaml" "${DATABASE_USER}" >"${rendered}"
place "${rendered}" /etc/temporal/config/production.yaml 0644
printf 'INSTANCE_CONNECTION_NAME=%s\n' "${INSTANCE_CONNECTION_NAME}" >"${rendered}"
place "${rendered}" /etc/temporal/instance.env 0644
rm -f "${rendered}"
place "${here}/dynamicconfig.yaml" /etc/temporal/config/dynamicconfig.yaml 0644
place "${here}/ui.yaml" /etc/temporal-ui/config/production.yaml 0644
for unit in cloud-sql-proxy temporal-server temporal-ui; do
  place "${here}/${unit}.service" "/etc/systemd/system/${unit}.service" 0644
done
systemctl daemon-reload

# Before the join, so the tailnet never sees more than 7233.
place "${here}/tailnet.nft" /etc/temporal/tailnet.nft 0644
place "${here}/tailnet-firewall.service" /etc/systemd/system/tailnet-firewall.service 0644
systemctl daemon-reload
systemctl enable tailnet-firewall >/dev/null 2>&1
if unapplied firewall || ! systemctl is-active --quiet tailnet-firewall; then
  systemctl restart tailnet-firewall
  applied firewall
fi

wait_for_port() {
  for _ in $(seq 1 60); do
    (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null && return 0
    sleep 2
  done
  echo "port $1 never opened" >&2
  exit 4
}

systemctl enable --now cloud-sql-proxy >/dev/null
# temporal-server Requires= the proxy, so restarting it restarts the server too. One group on
# purpose: any counted change has always restarted the proxy, then the server and UI.
if (( changes > 0 )) || unapplied temporal || ! systemctl is-active --quiet cloud-sql-proxy; then
  systemctl restart cloud-sql-proxy
fi
wait_for_port 5432

sql() { "${bin}/temporal-sql-tool" --plugin postgres12 --ep 127.0.0.1 -p 5432 -u "${DATABASE_USER}" --db "$1" "${@:2}"; }
# The postgres12 tool logs a tab-separated message and a JSON object with the database error.
missing_version_table() {
  python3 - "$1" <<'PY'
import json
import sys

missing = 'error reading current schema version:pq: relation "schema_version" does not exist'
with open(sys.argv[1]) as log:
    for line in log:
        fields = line.split("\t", 3)
        if len(fields) != 4 or fields[2] != "Unable to update SQL schema.":
            continue
        try:
            details = json.loads(fields[3])
        except json.JSONDecodeError:
            break
        sys.exit(0 if isinstance(details, dict) and details.get("error") == missing else 1)
sys.exit(1)
PY
}

for pair in temporal:postgresql/v12/temporal temporal_visibility:postgresql/v12/visibility; do
  database="${pair%%:*}"
  schema="${pair#*:}"
  log="$(mktemp)"
  # setup-schema can write 0.0 over an existing version when its own read fails.
  if ! sql "${database}" update-schema --schema-name "${schema}" >"${log}" 2>&1; then
    if ! missing_version_table "${log}" || ! {
      sql "${database}" setup-schema -v 0.0 && sql "${database}" update-schema --schema-name "${schema}"
    } >"${log}" 2>&1; then
      grep -E 'ERROR|FATAL' "${log}" >&2 || cat "${log}" >&2
      rm -f "${log}"
      exit 5
    fi
    changed "${database} schema created"
  elif grep -q 'Schema updated from' "${log}"; then
    changed "${database} schema upgraded"
  fi
  rm -f "${log}"
done

systemctl enable temporal-server temporal-ui >/dev/null
if (( changes > 0 )) || unapplied temporal; then
  systemctl restart temporal-server temporal-ui
else
  # Starting a running unit does nothing, so only a stopped one comes up.
  systemctl start temporal-server temporal-ui
fi
wait_for_port 7233
applied temporal

cli() {
  "${bin}/temporal" --address 127.0.0.1:7233 --tls-ca-path "${tls}/ca.pem" \
    --tls-cert-path "${tls}/server.pem" --tls-key-path "${tls}/server-key.pem" \
    --tls-server-name ge-temporal "$@"
}
for _ in $(seq 1 30); do cli operator cluster health >/dev/null 2>&1 && break; sleep 2; done
if ! cli operator namespace describe --namespace "${NAMESPACE}" >/dev/null 2>&1; then
  cli operator namespace create --namespace "${NAMESPACE}" --retention "${RETENTION}"
  changed "namespace ${NAMESPACE}"
fi

# The tailnet join waits for an operator to add the key's first version.
if key="$(gcloud secrets versions access latest --secret "${TAILSCALE_SECRET}" 2>/dev/null)"; then
  place "${here}/tailscaled.service" /etc/systemd/system/tailscaled.service 0644
  systemctl daemon-reload
  systemctl enable --now tailscaled >/dev/null
  if ! "${bin}/tailscale" status >/dev/null 2>&1; then
    "${bin}/tailscale" up --authkey "${key}" --hostname ge-temporal --accept-dns=false
    changed "tailnet join"
  fi
  # MagicDNS must never be the VM's only resolver: a wedged tailscaled (a live
  # migration on 2026-10-03) then cut the Cloud SQL proxy off from Google's APIs.
  "${bin}/tailscale" set --accept-dns=false
  # A running daemon keeps its old binary and unit until restarted. Restart it after the
  # calls above, which need it up.
  if unapplied tailscaled; then
    # The run comes over IAP and tailnet.nft admits only 7233 from the tailnet, so this cannot
    # cut its session; applied follows, so a failed restart is retried by the next run.
    systemctl restart tailscaled
  fi
  applied tailscaled
else
  echo "tailnet: no key version in ${TAILSCALE_SECRET} yet; reachable through IAP only"
fi

if (( changes == 0 )); then
  echo "no changes"
else
  echo "${changes} change(s)"
fi
