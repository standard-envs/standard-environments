#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"

require_env() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    echo "missing required environment variable: ${name}" >&2
    exit 2
  fi
}

for command_name in pg_restore psql; do
  if ! command -v "${command_name}" >/dev/null 2>&1; then
    echo "required command is unavailable: ${command_name}" >&2
    exit 2
  fi
done

require_env GE_DB_ROLLBACK_DUMP

if [[ "${GE_DB_ROLLBACK_CONFIRM:-}" != "restore-ge-dev-target" ]]; then
  echo "refusing rollback: set GE_DB_ROLLBACK_CONFIRM=restore-ge-dev-target" >&2
  exit 2
fi

if [[ ! -r "${GE_DB_ROLLBACK_DUMP}" ]]; then
  echo "rollback dump is not readable: ${GE_DB_ROLLBACK_DUMP}" >&2
  exit 2
fi

source "${repo_root}/infra/control-plane/scripts/database_target.sh"
bind_ge_dev_target rollback

target_database="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT current_database()')"
target_user="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT current_user')"
if [[ "${target_database}" != "ge" ]]; then
  echo "refusing target database '${target_database}'; expected ge" >&2
  exit 2
fi
if [[ "${target_user}" != "${GE_DB_MIGRATOR_USER}" ]]; then
  echo "refusing target user '${target_user}'; expected ${GE_DB_MIGRATOR_USER}" >&2
  exit 2
fi

other_target_sessions="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")"
if [[ "${other_target_sessions}" != "0" ]]; then
  echo "refusing rollback: ${other_target_sessions} other target session(s) remain" >&2
  exit 2
fi

pg_restore "${GE_DB_ROLLBACK_DUMP}" \
  --dbname="${TARGET_DATABASE_URL}" \
  --clean --if-exists --no-owner --no-acl --exit-on-error --single-transaction

psql "${TARGET_DATABASE_URL}" -X \
  -v ON_ERROR_STOP=1 \
  -v database_name="${target_database}" \
  -v runtime_user="${GE_DB_RUNTIME_USER}" \
  -v migrator_user="${GE_DB_MIGRATOR_USER}" \
  -f "${repo_root}/infra/control-plane/scripts/grant_runtime.sql"

invalid_indexes="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_index WHERE NOT indisvalid OR NOT indisready")"
if [[ "${invalid_indexes}" != "0" ]]; then
  echo "rollback verification failed: ${invalid_indexes} invalid or unready index(es)" >&2
  exit 1
fi

echo "rollback restored and index validity verified for ${target_database}"
