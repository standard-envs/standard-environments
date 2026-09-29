#!/usr/bin/env bash
# One logical dump of the GE database into the dump bucket: the nightly Cloud Run job.
# It checks the dump before uploading and never replaces an object that already exists.
set -euo pipefail

bucket="${GE_DB_DUMP_BUCKET:?GE_DB_DUMP_BUCKET is required}"
database="${GE_DB_DUMP_DATABASE:-ge}"
min_tables="${GE_DB_DUMP_MIN_TABLES:-100}"
min_bytes="${GE_DB_DUMP_MIN_BYTES:-10000000}"
storage_api="${GE_DB_DUMP_STORAGE_API:-https://storage.googleapis.com}"
token_url="${GE_DB_DUMP_TOKEN_URL:-http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token}"

work="$(mktemp -d "${TMPDIR:-/tmp}/ge-db-dump.XXXXXX")"
sockets=""
proxy_pid=""
cleanup() {
  if [[ -n "${proxy_pid}" ]]; then
    kill "${proxy_pid}" 2>/dev/null || true
  fi
  rm -rf "${work}" ${sockets:+"${sockets}"}
}
trap cleanup EXIT

fail() {
  echo "ge-db-dump: $*" >&2
  exit 1
}

# In the job, the pinned proxy logs in as the job's own IAM database user.
if [[ -n "${GE_DB_DUMP_INSTANCE:-}" ]]; then
  PGUSER="${GE_DB_DUMP_USER:?GE_DB_DUMP_USER is required with GE_DB_DUMP_INSTANCE}"
  # Short and outside TMPDIR: libpq refuses socket paths over 103 bytes.
  sockets="$(mktemp -d /tmp/ge-sql.XXXXXX)"
  cloud-sql-proxy --unix-socket "${sockets}" --auto-iam-authn "${GE_DB_DUMP_INSTANCE}" \
    >"${work}/proxy.log" 2>&1 &
  proxy_pid=$!
  PGHOST="${sockets}/${GE_DB_DUMP_INSTANCE}"
  for _ in $(seq 1 60); do
    [[ -S "${PGHOST}/.s.PGSQL.5432" ]] && break
    if ! kill -0 "${proxy_pid}" 2>/dev/null; then
      cat "${work}/proxy.log" >&2
      fail "the Cloud SQL proxy exited"
    fi
    sleep 0.5
  done
  [[ -S "${PGHOST}/.s.PGSQL.5432" ]] || fail "the Cloud SQL proxy socket never appeared"
  export PGHOST PGUSER
  unset PGPORT
fi
export PGDATABASE="${database}"

server_num="$(psql -XAtc 'show server_version_num')"
client_version="$(pg_dump --version)"
[[ "${client_version}" =~ \)\ ([0-9]+)\. ]] || fail "cannot parse ${client_version}"
client_major="${BASH_REMATCH[1]}"
if ((client_major != server_num / 10000)); then
  fail "pg_dump ${client_major} does not match server ${server_num}"
fi
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dump="${work}/dump"
pg_dump --format=custom --no-owner --no-acl --file="${dump}"
# The head comes from the dump's own snapshot, so a migration mid-night cannot mislabel it.
head="$(pg_restore --data-only --table=alembic_version --file=- "${dump}" |
  awk '/^COPY /{copy=1; next} copy && !seen && $0 != "\\." {print; seen=1}')"
[[ "${head}" =~ ^[A-Za-z0-9_]+$ ]] || fail "unexpected Alembic head: ${head}"
object="ge/${stamp:0:4}/${stamp:4:2}/ge-${stamp}-${head}"

bytes="$(wc -c <"${dump}" | tr -d ' ')"
((bytes >= min_bytes)) || fail "dump is ${bytes} bytes, under the ${min_bytes}-byte floor"
pg_restore --list "${dump}" >"${work}/toc" || fail "pg_restore cannot read the dump"
tables="$(grep -c ' TABLE DATA public ' "${work}/toc" || true)"
grep -q ' TABLE DATA public alembic_version ' "${work}/toc" ||
  fail "the dump has no alembic_version data"
((tables >= min_tables)) || fail "dump holds ${tables} tables, under the floor of ${min_tables}"

python3 - "${dump}" "${work}/manifest.json" "${object}" "${bytes}" "${tables}" "${head}" \
  "${server_num}" "${client_version}" <<'PY'
import base64, hashlib, json, os, sys

dump, out, object_name, size, tables, head, server, client = sys.argv[1:]
md5, sha256 = hashlib.md5(), hashlib.sha256()
with open(dump, "rb") as handle:
    for block in iter(lambda: handle.read(1 << 20), b""):
        md5.update(block)
        sha256.update(block)
manifest = {
    "object": f"{object_name}.dump",
    "bytes": int(size),
    "md5": base64.b64encode(md5.digest()).decode(),
    "sha256": sha256.hexdigest(),
    "table_data_entries": int(tables),
    "alembic_head": head,
    "server_version_num": int(server),
    "pg_dump_version": client,
    "execution": os.environ.get("CLOUD_RUN_EXECUTION", ""),
}
with open(out, "w") as handle:
    json.dump(manifest, handle, indent=2)
PY

token="$(curl -fsS -H 'Metadata-Flavor: Google' "${token_url}" |
  python3 -c 'import json, sys; print(json.load(sys.stdin)["access_token"])')"

md5_of() {
  python3 - "$1" <<'PY'
import base64, hashlib, sys

digest = hashlib.md5()
with open(sys.argv[1], "rb") as handle:
    for block in iter(lambda: handle.read(1 << 20), b""):
        digest.update(block)
print(base64.b64encode(digest.digest()).decode())
PY
}

# ifGenerationMatch=0 refuses to replace an existing object; GCS's size and md5 must match.
upload() {
  local file="$1" name="$2" content_type="$3" encoded status
  encoded="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "${name}")"
  status="$(curl -sS -o "${work}/response" -w '%{http_code}' -X POST -T "${file}" \
    -H "Authorization: Bearer ${token}" -H "Content-Type: ${content_type}" \
    "${storage_api}/upload/storage/v1/b/${bucket}/o?uploadType=media&ifGenerationMatch=0&name=${encoded}")"
  [[ "${status}" == 200 ]] || fail "upload of ${name} answered ${status}: $(head -c 500 "${work}/response")"
  if ! python3 - "${work}/response" "$(wc -c <"${file}" | tr -d ' ')" "$(md5_of "${file}")" <<'PY'; then
import json, sys

stored = json.load(open(sys.argv[1]))
sys.exit(0 if (str(stored.get("size")), stored.get("md5Hash")) == (sys.argv[2], sys.argv[3]) else 1)
PY
    fail "GCS stored ${name} with a different size or md5"
  fi
}

upload "${dump}" "${object}.dump" application/octet-stream
upload "${work}/manifest.json" "${object}.json" application/json
echo "ge-db-dump: wrote gs://${bucket}/${object}.dump (${bytes} bytes, ${tables} tables, head ${head})"
