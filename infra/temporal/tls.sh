#!/usr/bin/env bash
# mTLS for hosted Temporal: `init` stores the CA and server pair once; `client <name> <dir>`
# mints a client pair into <dir>, `client-secret <name>` into one secret <prefix>-client-<name>.
set -euo pipefail

: "${PROJECT:?set PROJECT (the GCP project id)}"
: "${TLS_SECRET_PREFIX:?set TLS_SECRET_PREFIX (terraform output temporal_tls_secret_prefix)}"
SERVER_NAME="${SERVER_NAME:-ge-temporal}"
p="${TLS_SECRET_PREFIX}"

# A client named ca, in any case or path spelling, would write its pair over the CA files
# it is signed with (a Mac's filesystem reads CA.pem as ca.pem).
named="${2:-}"
if [[ "${1:-}" =~ ^client(-secret)?$ && "${named##*/}" == [Cc][Aa] ]]; then
  echo "tls: a client cannot be named ca, because its files would overwrite the CA files" >&2
  exit 2
fi

# Key material passes through here: a private folder this script owns, removed on exit.
umask 077
mkdir -p "${HOME}/.cache/ge-ops"
# A killed run cannot run its trap: clear each folder whose owner (the pid in its name)
# is no longer running, and any a day old, since a pid can be reused. The age pass does
# not ask whether the owner is alive (Codex, #728): a run a day old is a hung terminal,
# and telling a reused pid from its owner needs a start time each OS's ps prints its own way.
for left in "${HOME}/.cache/ge-ops"/tls.*; do
  owner="${left##*/tls.}"
  [[ "${owner%%.*}" =~ ^[0-9]+$ ]] && kill -0 "${owner%%.*}" 2>/dev/null || rm -rf -- "${left}"
done
find "${HOME}/.cache/ge-ops" -mindepth 1 -maxdepth 1 -name 'tls.*' -mmin +1440 -exec rm -rf {} +
work="$(mktemp -d "${HOME}/.cache/ge-ops/tls.$$.XXXXXX")"
trap 'rm -rf "${work}"' EXIT

# A failed lookup stops the run: reading it as "none yet" would mint a second CA.
has_version() {
  local found
  found="$(gcloud secrets versions list "$1" --project "${PROJECT}" --verbosity=error \
    --filter=state=enabled --limit=1 --format='value(name)')" || exit 1
  [[ -n "${found}" ]]
}
put() { gcloud secrets versions add "$1" --project "${PROJECT}" --data-file="$2" >/dev/null; }
get() { gcloud secrets versions access latest --secret "$1" --project "${PROJECT}" >"$2"; }

# Two init runs, on any hosts, take turns, so no pair mixes two issuances: a run holds the
# CA key secret's tls_init annotation, set only while the secret's etag is the one it read.
holder="${HOSTNAME} pid $$ at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
# The clear command for a lock left by a gone run, tied to the etag read with that lock.
clear_lock() {
  local etag
  [[ -n "$1" ]] || return 1
  etag="$(printf '%q' "$1")"
  echo "gcloud secrets update ${p}-ca-key --project ${PROJECT} --etag=${etag} --remove-annotations=tls_init"
}
# Print the CA key secret's etag, a tab, and the tls_init holder if set. Review note:
# gcloud 596's value() keeps etag quotes, which --etag needs, and prints the tab when unset.
describe() {
  gcloud secrets describe "${p}-ca-key" --project "${PROJECT}" --verbosity=error \
    --format='value(etag,annotations.tls_init)'
}
# Take the lock or exit 1 having written nothing.
lock() {
  local found
  found="$(describe)" || exit 1
  if [[ "${found}" == *$'\t'?* ]]; then
    echo "tls: another init holds ${p}-ca-key (${found#*$'\t'}); clear a lock left by a run that is gone with: $(clear_lock "${found%%$'\t'*}")" >&2
    exit 1
  fi
  trap 'rm -rf "${work}"; unlock' EXIT
  gcloud secrets update "${p}-ca-key" --project "${PROJECT}" --etag="${found%%$'\t'*}" \
    --update-annotations="tls_init=${holder}" >/dev/null || {
    echo "tls: another init took ${p}-ca-key first, or gcloud refused as above; this run wrote nothing" >&2
    exit 1
  }
}
# Clear this run's value only, by the etag read with it, so a lock taken since stays.
unlock() {
  local found etag
  if found="$(describe)" && [[ "${found#*$'\t'}" != "${holder}" ]]; then
    return 0
  fi
  etag="${found%%$'\t'*}"
  if [[ -n "${etag}" ]] && gcloud secrets update "${p}-ca-key" --project "${PROJECT}" \
    --etag="${etag}" --remove-annotations=tls_init >/dev/null; then
    return 0
  fi
  if [[ -n "${etag}" ]]; then
    echo "tls: could not clear this run's lock; clear it with: $(clear_lock "${etag}")" >&2
  else
    echo "tls: could not clear this run's lock; run init again to read it and use the --etag command it prints" >&2
  fi
}

# Sign <out>.pem and <out>-key.pem for CN <name> with the CA in the work dir.
mint() {
  local name="$1" out="$2" extensions="$3"
  openssl req -new -sha256 -newkey ec -pkeyopt ec_paramgen_curve:P-256 \
    -pkeyopt ec_param_enc:named_curve -nodes -subj "/CN=${name}" \
    -keyout "${out}-key.pem" -out "${work}/${name}.csr" 2>/dev/null
  printf '%b' "${extensions}" >"${work}/${name}.ext"
  openssl x509 -req -sha256 -in "${work}/${name}.csr" -CA "${work}/ca.pem" -CAkey "${work}/ca-key.pem" \
    -set_serial "0x$(openssl rand -hex 16)" -days 825 -extfile "${work}/${name}.ext" \
    -out "${out}.pem" 2>/dev/null
}

# Key identifiers spelled out: OpenSSL 4 stopped adding them, and Python 3.13 refuses a chain without.
leaf="basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"

case "${1:-}" in
  init)
    lock
    if has_version "${p}-ca-cert"; then
      echo "tls: CA already in ${p}-ca-cert"
    else
      openssl req -x509 -sha256 -newkey ec -pkeyopt ec_paramgen_curve:P-256 \
        -pkeyopt ec_param_enc:named_curve -nodes -days 3650 \
        -subj "/CN=${p} CA" -keyout "${work}/ca-key.pem" -out "${work}/ca.pem" \
        -addext "basicConstraints=critical,CA:TRUE" -addext "keyUsage=critical,keyCertSign,cRLSign" \
        -addext "subjectKeyIdentifier=hash" 2>/dev/null
      # The key first, so a CA certificate never exists without the key that signs for it.
      put "${p}-ca-key" "${work}/ca-key.pem"
      put "${p}-ca-cert" "${work}/ca.pem"
      echo "tls: CA created"
    fi
    if has_version "${p}-server-cert"; then
      echo "tls: server certificate already in ${p}-server-cert"
    else
      get "${p}-ca-cert" "${work}/ca.pem"
      get "${p}-ca-key" "${work}/ca-key.pem"
      # The server also dials its own frontend (system worker, UI, CLI), so it is a client too.
      mint "${SERVER_NAME}" "${work}/server" "${leaf}extendedKeyUsage=serverAuth,clientAuth\nsubjectAltName=DNS:${SERVER_NAME},DNS:localhost,IP:127.0.0.1\n"
      put "${p}-server-key" "${work}/server-key.pem"
      put "${p}-server-cert" "${work}/server.pem"
      echo "tls: server certificate created for ${SERVER_NAME}"
    fi
    ;;
  client)
    name="${2:?usage: tls.sh client <name> <dir>}"
    dir="${3:?usage: tls.sh client <name> <dir>}"
    mkdir -p "${dir}"
    dir="$(cd "${dir}" && pwd -P)"
    get "${p}-ca-cert" "${work}/ca.pem"
    get "${p}-ca-key" "${work}/ca-key.pem"
    cp "${work}/ca.pem" "${dir}/ca.pem"
    mint "${name}" "${dir}/${name}" "${leaf}extendedKeyUsage=clientAuth\n"
    cat <<ENV
GE_TEMPORAL__TLS_CA_FILE=${dir}/ca.pem
GE_TEMPORAL__TLS_CERT_FILE=${dir}/${name}.pem
GE_TEMPORAL__TLS_KEY_FILE=${dir}/${name}-key.pem
GE_TEMPORAL__TLS_SERVER_NAME=${SERVER_NAME}
ENV
    ;;
  client-secret)
    name="${2:?usage: tls.sh client-secret <name>}"
    get "${p}-ca-cert" "${work}/ca.pem"
    get "${p}-ca-key" "${work}/ca-key.pem"
    # The key exists only in the mode-0700 work dir the trap removes. One version holds
    # certificate and key, so a failed rerun can never leave a mismatched pair.
    mint "${name}" "${work}/${name}" "${leaf}extendedKeyUsage=clientAuth\n"
    cat "${work}/${name}.pem" "${work}/${name}-key.pem" >"${work}/${name}-pair.pem"
    put "${p}-client-${name}" "${work}/${name}-pair.pem"
    echo "tls: client certificate and key for ${name} in ${p}-client-${name}"
    ;;
  *)
    echo "usage: tls.sh init | tls.sh client <name> <dir> | tls.sh client-secret <name>" >&2
    exit 2
    ;;
esac
