#!/usr/bin/env bash
# Restore a dump file into a new local ge_test_* database and print its Alembic head.
# Usage: restore.sh <file.dump> [database name, default ge_test_restore]
set -euo pipefail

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

psql "${server}/postgres" -v ON_ERROR_STOP=1 -qc "create database ${name}"
pg_restore --dbname="${server}/${name}" --no-owner --no-acl --exit-on-error "${dump}"
psql "${server}/${name}" -Atc 'select version_num from alembic_version'
