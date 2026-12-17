#!/usr/bin/env bash
# Restore a dump file into a new local ge_test_* database and print its Alembic head.
# Usage: restore.sh <file.dump> [database name, default ge_test_restore]
set -euo pipefail

# A libpq hostaddr can override the URI's loopback host, including via a service.
unset PGHOSTADDR PGSERVICE PGSERVICEFILE

dump="${1:?usage: restore.sh <file.dump> [ge_test_* database]}"
name="${2:-ge_test_restore}"
server="${GE_DB_DUMP_RESTORE_SERVER:-postgresql://ge:ge@localhost:5432}"
# Loopback only: an inherited URL must not carry production data to another host.
if [[ ! "${server}" =~ ^postgresql://[^@/]*@(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?$ ]]; then
  echo "restore.sh: ${server} is not a local server; restores stay on this machine" >&2
  exit 2
fi
if [[ ! "${name}" =~ ^ge_test_[a-z0-9_]+$ ]]; then
  echo "restore.sh: ${name} is not a ge_test_* database; restores go nowhere else" >&2
  exit 2
fi
[[ -f "${dump}" ]] || { echo "restore.sh: no dump at ${dump}" >&2; exit 2; }
for tool in psql pg_restore awk python3; do
  command -v "${tool}" >/dev/null 2>&1 || {
    echo "restore.sh: ${tool} is required on PATH" >&2
    exit 2
  }
done

mkdir -p "${HOME}/.cache/ge-db-restore"
work="$(mktemp -d "${HOME}/.cache/ge-db-restore/toc.XXXXXX")"
trap 'exec 3<&- 2>/dev/null || true; rm -rf "${work}"' EXIT
# Pin one open descriptor so rotation cannot split TOC and data without copying the dump.
exec 3<"${dump}"
# The archive installs the destination's default version; superuser/trust control CREATE.
psql "${server}/postgres" -XAt -v ON_ERROR_STOP=1 -c "
  SELECT v.name FROM pg_available_extension_versions v
  JOIN pg_available_extensions e ON e.name = v.name AND e.default_version = v.version
  JOIN pg_roles r ON r.rolname = current_user
  WHERE NOT r.rolsuper AND v.superuser AND NOT v.trusted
" 3<&- >"${work}/untrusted"
pg_restore --list <&3 >"${work}/all"
python3 -c 'import os; os.lseek(3, 0, 0)'
# Review finding (TOC field offset) shown invalid: active pg_restore --list rows omit
# leading `;` (e.g. `2; 3079 16400 EXTENSION - name`), so type is $4 and name is $6/$7.
awk '
  FILENAME == ARGV[1] { untrusted[$0] = 1; next }
  $4 == "EXTENSION" && $5 == "-" && ($6 in untrusted) { next }
  $4 == "COMMENT" && $5 == "-" && $6 == "EXTENSION" && ($7 in untrusted) { next }
  { print }
' "${work}/untrusted" "${work}/all" >"${work}/selected"

# Review findings (extension types/opclasses and config-dump TABLE DATA) shown invalid:
# GE creates only pg_trgm (trusted, kept) and pg_stat_statements (views/functions only,
# no types, opclasses or config tables); --exit-on-error aborting on future ones is intended.
psql "${server}/postgres" -X -v ON_ERROR_STOP=1 -qc "create database ${name}" 3<&-
pg_restore --dbname="${server}/${name}" --no-owner --no-acl --exit-on-error \
  --use-list="${work}/selected" <&3
exec 3<&-
psql "${server}/${name}" -XAtc 'select version_num from alembic_version'
