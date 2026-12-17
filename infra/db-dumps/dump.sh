#!/usr/bin/env bash
# One logical dump of the GE database into GE_DB_DUMP_DEST/current/ge.dump on this Mac: the
# nightly backup. A dump replaces last night's only after it passes every check below.
set -euo pipefail
umask 077 # the dump holds user emails

dest="${GE_DB_DUMP_DEST:?GE_DB_DUMP_DEST is required}"
database="${GE_DB_DUMP_DATABASE:-ge}"
min_tables="${GE_DB_DUMP_MIN_TABLES:-100}"
min_bytes="${GE_DB_DUMP_MIN_BYTES:-10000000}"

# Report a failed check and stop; the EXIT trap removes tonight's unpublished generation.
fail() {
  echo "ge-db-dump: $*" >&2
  exit 1
}

# An unmounted external drive must not become a folder on the boot disk.
[[ -d "${dest}" ]] || fail "destination ${dest} is missing (drive not mounted?)"
# One run at a time per folder: pruning must never remove another run's generation.
exec 9>>"${dest}/.ge-backup.lock"
python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null ||
  fail "another backup run holds ${dest}"
# Tonight's generation, beside the destination so publishing is one rename and nothing is
# under /tmp; `current` points at the published one.
work="$(mktemp -d "${dest}/.ge-db-dump.XXXXXX")"
sockets=""
proxy_pid=""
# Stop the proxy, drop its socket folder, and remove tonight's generation unless it is published.
cleanup() {
  if [[ -n "${proxy_pid}" ]]; then
    kill "${proxy_pid}" 2>/dev/null || true
  fi
  rm -rf ${sockets:+"${sockets}"}
  # The link, not a flag, says what is published: a signal can land right after the swap.
  [[ "$(readlink "${dest}/current" 2>/dev/null)" == "$(basename "${work}")" ]] || rm -rf "${work}"
}
trap cleanup EXIT

# The pinned proxy logs in as the dump account's IAM database user, impersonated by the operator.
if [[ -n "${GE_DB_DUMP_INSTANCE:-}" ]]; then
  PGUSER="${GE_DB_DUMP_USER:?GE_DB_DUMP_USER is required with GE_DB_DUMP_INSTANCE}"
  impersonate=()
  if [[ -n "${GE_DB_DUMP_IMPERSONATE:-}" ]]; then
    impersonate=(--impersonate-service-account "${GE_DB_DUMP_IMPERSONATE}")
  fi
  # Short and outside /tmp: libpq refuses socket paths over 103 bytes.
  socket_root="${GE_DB_DUMP_SOCKET_ROOT:-${HOME}/.cache}"
  mkdir -p "${socket_root}"
  sockets="$(mktemp -d "${socket_root}/ge-sql.XXXXXX")"
  cloud-sql-proxy --unix-socket "${sockets}" --auto-iam-authn \
    ${impersonate[@]+"${impersonate[@]}"} "${GE_DB_DUMP_INSTANCE}" >"${sockets}/proxy.log" 2>&1 9>&- & # no lock for a stray proxy
  proxy_pid=$!
  PGHOST="${sockets}/${GE_DB_DUMP_INSTANCE}"
  for _ in $(seq 1 60); do
    [[ -S "${PGHOST}/.s.PGSQL.5432" ]] && break
    if ! kill -0 "${proxy_pid}" 2>/dev/null; then
      cat "${sockets}/proxy.log" >&2
      fail "the Cloud SQL proxy exited"
    fi
    sleep 0.5
  done
  [[ -S "${PGHOST}/.s.PGSQL.5432" ]] || fail "the Cloud SQL proxy socket never appeared"
  export PGHOST PGUSER
  source "$(dirname "${BASH_SOURCE[0]}")/libpq.sh"
  clear_libpq_destination_overrides
fi
export PGDATABASE="${database}"

server_num="$(psql -XAtc 'show server_version_num')"
client_version="$(pg_dump --version)"
[[ "${client_version}" =~ \)\ ([0-9]+)\. ]] || fail "cannot parse ${client_version}"
client_major="${BASH_REMATCH[1]}"
if ((client_major != server_num / 10000)); then
  fail "pg_dump ${client_major} does not match server ${server_num}"
fi
# The backup is the migrator's data: schemas another role owns (zero-cache's replication state,
# which it creates again when missing) are left out and named in the manifest.
excluded="$(psql -XAtc "select nspname from pg_namespace where nspname <> 'public'
  and nspname !~ '^pg_' and nspname <> 'information_schema' and nspowner <>
  (select relowner from pg_class where oid = 'public.alembic_version'::regclass) order by 1")" ||
  fail "cannot list the schemas another role owns"
skip=()
while IFS= read -r schema; do
  if [[ -n "${schema}" ]]; then
    skip+=(--exclude-schema="\"${schema//\"/\"\"}\"")
  fi
done <<<"${excluded}"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
dump="${work}/ge.dump"
# A table lock held past ten minutes (a migration, say) fails the night instead of hanging it.
# Publications are Zero's replication setup (zero-cache and infra/zero/bootstrap.py create
# them), and Zero's own names tables left out above, which a restore could not add.
pg_dump --format=custom --no-owner --no-acl --no-publications --lock-wait-timeout=600s \
  ${skip[@]+"${skip[@]}"} --file="${dump}"
# The head comes from the dump's own snapshot, so a migration mid-night cannot mislabel it.
head="$(pg_restore --data-only --table=alembic_version --file=- "${dump}" |
  awk '/^COPY /{copy=1; next} copy && !seen && $0 != "\\." {print; seen=1}')"
[[ "${head}" =~ ^[A-Za-z0-9_]+$ ]] || fail "unexpected Alembic head: ${head}"

bytes="$(wc -c <"${dump}" | tr -d ' ')"
((bytes >= min_bytes)) || fail "dump is ${bytes} bytes, under the ${min_bytes}-byte floor"
pg_restore --list "${dump}" >"${work}/toc" || fail "pg_restore cannot read the dump"
tables="$(grep -c ' TABLE DATA public ' "${work}/toc" || true)"
grep -q ' TABLE DATA public alembic_version ' "${work}/toc" ||
  fail "the dump has no alembic_version data"
((tables >= min_tables)) || fail "dump holds ${tables} tables, under the floor of ${min_tables}"

python3 - "${dump}" "${work}/ge.json" "${stamp}" "${bytes}" "${tables}" "${head}" \
  "${server_num}" "${client_version}" "${excluded}" <<'PY'
import hashlib, json, sys

dump, out, stamp, size, tables, head, server, client, excluded = sys.argv[1:]
sha256 = hashlib.sha256()
with open(dump, "rb") as handle:
    for block in iter(lambda: handle.read(1 << 20), b""):
        sha256.update(block)
manifest = {
    "dumped_at": stamp,
    "bytes": int(size),
    "sha256": sha256.hexdigest(),
    "table_data_entries": int(tables),
    "alembic_head": head,
    "server_version_num": int(server),
    "pg_dump_version": client,
    "excluded_schemas": [name for name in excluded.splitlines() if name],
}
with open(out, "w") as handle:
    json.dump(manifest, handle, indent=2)
PY

rm -f "${work}/toc"

# One rename swaps the dump and its manifest together, so a crash leaves one whole pair.
link="${dest}/.current.new"
rm -f "${link}"
ln -s "$(basename "${work}")" "${link}"
python3 -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "${link}" "${dest}/current"
for old in "${dest}"/.ge-db-dump.*; do
  [[ "${old}" == "${work}" ]] || rm -rf "${old}"
done
echo "ge-db-dump: wrote ${dest}/current/ge.dump (${bytes} bytes, ${tables} tables, head ${head})"
if [[ -n "${excluded}" ]]; then
  echo "ge-db-dump: left out schemas another role owns: ${excluded//$'\n'/, }"
fi
