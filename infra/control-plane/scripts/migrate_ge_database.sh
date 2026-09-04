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

for command_name in pg_dump pg_restore psql uv; do
  if ! command -v "${command_name}" >/dev/null 2>&1; then
    echo "required command is unavailable: ${command_name}" >&2
    exit 2
  fi
done

require_env SOURCE_DATABASE_URL
require_env TARGET_DATABASE_URL
require_env TARGET_API_DATABASE_URL
require_env GE_DB_RUNTIME_USER
require_env GE_DB_MIGRATOR_USER

if [[ "${GE_DB_CUTOVER_CONFIRM:-}" != "replace-ge-dev-target" ]]; then
  echo "refusing destructive cutover: set GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target" >&2
  exit 2
fi

if [[ "${SOURCE_DATABASE_URL}" == "${TARGET_DATABASE_URL}" ]]; then
  echo "source and target database URLs must differ" >&2
  exit 2
fi

repository_heads="$(cd "${repo_root}/services/api" && uv run alembic heads)"
if [[ "$(printf '%s\n' "${repository_heads}" | sed '/^[[:space:]]*$/d' | wc -l | tr -d ' ')" != "1" ]]; then
  echo "refusing cutover: repository does not have exactly one Alembic head" >&2
  exit 2
fi
repository_head="$(printf '%s\n' "${repository_heads}" | awk 'NF { print $1 }')"

source_database="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT current_database()')"
target_database="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT current_database()')"
if [[ "${target_database}" != "ge" ]]; then
  echo "refusing target database '${target_database}'; expected ge" >&2
  exit 2
fi

source_revision="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT version_num FROM alembic_version')"
if [[ "${source_revision}" != "${repository_head}" ]]; then
  echo "refusing cutover: source revision ${source_revision} is not repository head ${repository_head}" >&2
  exit 2
fi

other_source_sessions="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")"
if [[ "${other_source_sessions}" != "0" ]]; then
  echo "refusing cutover: ${other_source_sessions} other source session(s) remain; stop API, worker, and orchestrator" >&2
  exit 2
fi

cutover_dir="$(mktemp -d "${TMPDIR:-/tmp}/ge-cloud-sql-cutover.XXXXXX")"
chmod 700 "${cutover_dir}"
source_dump="${cutover_dir}/source.dump"
target_rollback_dump="${cutover_dir}/target-before.dump"
cutover_succeeded=false

cleanup() {
  if [[ "${cutover_succeeded}" == "true" && "${KEEP_CUTOVER_DUMPS:-0}" != "1" ]]; then
    rm -f "${source_dump}" "${target_rollback_dump}"
    rmdir "${cutover_dir}"
  else
    echo "cutover artifacts retained at ${cutover_dir}" >&2
  fi
}
trap cleanup EXIT

echo "capturing rollback snapshot of ${target_database}"
pg_dump "${TARGET_DATABASE_URL}" --format=custom --no-owner --no-acl --file="${target_rollback_dump}"

echo "dumping quiesced source database ${source_database}"
pg_dump "${SOURCE_DATABASE_URL}" --format=custom --no-owner --no-acl --file="${source_dump}"

other_source_sessions="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")"
if [[ "${other_source_sessions}" != "0" ]]; then
  echo "refusing restore: ${other_source_sessions} source session(s) appeared during the dump" >&2
  exit 2
fi

echo "restoring source into ${target_database} as one transaction"
pg_restore "${source_dump}" \
  --dbname="${TARGET_DATABASE_URL}" \
  --clean --if-exists --no-owner --no-acl --exit-on-error --single-transaction

echo "applying the repository Alembic head"
(
  cd "${repo_root}/services/api"
  GE_API_DATABASE_URL="${TARGET_API_DATABASE_URL}" uv run alembic upgrade head
  GE_API_DATABASE_URL="${TARGET_API_DATABASE_URL}" uv run alembic current
)

echo "granting runtime DML privileges"
psql "${TARGET_DATABASE_URL}" -X \
  -v ON_ERROR_STOP=1 \
  -v database_name="${target_database}" \
  -v runtime_user="${GE_DB_RUNTIME_USER}" \
  -v migrator_user="${GE_DB_MIGRATOR_USER}" \
  -f "${repo_root}/infra/control-plane/scripts/grant_runtime.sql"

source_counts="${cutover_dir}/source-counts.tsv"
target_counts="${cutover_dir}/target-counts.tsv"

compare_counts() {
  local database_url="$1"
  local output_file="$2"
  psql "${database_url}" -XAt -v ON_ERROR_STOP=1 >"${output_file}" <<'SQL'
SELECT format(
  'SELECT %L || E''\t'' || count(*) FROM %I.%I',
  tablename,
  schemaname,
  tablename
)
FROM pg_catalog.pg_tables
WHERE schemaname = 'public'
ORDER BY tablename
\gexec
SQL
}

compare_counts "${SOURCE_DATABASE_URL}" "${source_counts}"
compare_counts "${TARGET_DATABASE_URL}" "${target_counts}"
if ! diff -u "${source_counts}" "${target_counts}"; then
  echo "row-count verification failed; target can be restored from ${target_rollback_dump}" >&2
  exit 1
fi

invalid_indexes="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_index WHERE NOT indisvalid OR NOT indisready")"
if [[ "${invalid_indexes}" != "0" ]]; then
  echo "verification failed: ${invalid_indexes} invalid or unready index(es)" >&2
  exit 1
fi

cutover_succeeded=true
echo "cutover verified: table row counts match and all indexes are valid"
