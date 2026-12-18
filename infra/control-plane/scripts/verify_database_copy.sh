#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd -P)"

require_env() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    echo "missing required environment variable: ${name}" >&2
    exit 2
  fi
}

for command_name in diff mktemp psql; do
  if ! command -v "${command_name}" >/dev/null 2>&1; then
    echo "required command is unavailable: ${command_name}" >&2
    exit 2
  fi
done

require_env SOURCE_DATABASE_URL
require_env TARGET_DATABASE_URL

if [[ "${SOURCE_DATABASE_URL}" == "${TARGET_DATABASE_URL}" ]]; then
  echo "source and target database URLs must differ" >&2
  exit 2
fi

source "${repo_root}/infra/control-plane/scripts/database_target.sh"
bind_ge_dev_target verification
assert_distinct_databases "${SOURCE_DATABASE_URL}" "${TARGET_DATABASE_URL}"

# Table names, row counts and checksums only. The cutover passes its own folder; a
# standalone run uses logs/db-verify in this checkout, the ignored folder an operator
# run's working files go to. Not ~/.cache (Codex, #728): that is for test temp, and
# GE_DB_VERIFY_SCRATCH_ROOT already covers a checkout that cannot be written.
verification_root="${GE_DB_VERIFY_SCRATCH_ROOT:-${repo_root}/logs/db-verify}"
mkdir -p "${verification_root}"
verification_dir="$(mktemp -d "${verification_root%/}/ge-cloud-sql-verify.XXXXXX")"
cleanup() {
  rm -f "${verification_dir}"/*.tsv
  rmdir "${verification_dir}"
}
trap cleanup EXIT

query_to_file() {
  local database_url="$1"
  local output_file="$2"
  local query="$3"
  psql "${database_url}" -XAt -v ON_ERROR_STOP=1 -c "${query}" >"${output_file}"
}

table_fingerprints_to_file() {
  local database_url="$1"
  local output_file="$2"
  psql "${database_url}" -qXAt -v ON_ERROR_STOP=1 >"${output_file}" <<'SQL'
SET client_encoding TO 'UTF8';
SET TimeZone TO 'UTC';
SET DateStyle TO 'ISO, YMD';
SET IntervalStyle TO 'postgres';
SET bytea_output TO 'hex';
-- The cutover checks pg_database.datlocprovider, which requires PostgreSQL 15 or later.
-- Keep exact float output. Rounding for pre-12 servers can hide differences between stored values.
SET extra_float_digits TO 3;
-- Hash each row's text as UTF-8, so a source and target in different server encodings
-- compare characters rather than stored bytes.
-- Reviews, shown invalid: md5 takes bytea (pg_proc on PostgreSQL 18.7 lists md5(bytea)), so
-- convert_to's result needs no encode(). A SQL_ASCII source is not converted, so its bytes hash
-- as stored; valid UTF-8 bytes hash as on a UTF8 server, and other bytes stop this query.
SELECT format(
  $query$SELECT %L || E'\t' || count(*) || E'\t' ||
    md5(COALESCE(string_agg(row_hash, '' ORDER BY row_hash), ''))
  FROM (
    SELECT md5(convert_to(row_to_json(source_row)::text, 'UTF8')) AS row_hash
    FROM %I.%I AS source_row
  ) AS row_hashes$query$,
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

sequence_states_to_file() {
  local database_url="$1"
  local output_file="$2"
  psql "${database_url}" -qXAt -v ON_ERROR_STOP=1 >"${output_file}" <<'SQL'
SET client_encoding TO 'UTF8';
SELECT format(
  $query$SELECT %L || E'\t' || last_value::text || E'\t' || is_called::text
    FROM %I.%I$query$,
  sequencename,
  schemaname,
  sequencename
)
FROM pg_catalog.pg_sequences
WHERE schemaname = 'public'
ORDER BY sequencename
\gexec
SQL
}

table_fingerprints_to_file "${SOURCE_DATABASE_URL}" "${verification_dir}/source-counts.tsv"
table_fingerprints_to_file "${TARGET_DATABASE_URL}" "${verification_dir}/target-counts.tsv"
if ! diff -u "${verification_dir}/source-counts.tsv" "${verification_dir}/target-counts.tsv"; then
  echo "verification failed: public table counts or content fingerprints differ" >&2
  exit 1
fi

sequence_states_to_file "${SOURCE_DATABASE_URL}" "${verification_dir}/source-sequences.tsv"
sequence_states_to_file "${TARGET_DATABASE_URL}" "${verification_dir}/target-sequences.tsv"
if ! diff -u "${verification_dir}/source-sequences.tsv" "${verification_dir}/target-sequences.tsv"; then
  echo "verification failed: public sequence positions differ" >&2
  exit 1
fi

source_revision="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT version_num FROM alembic_version')"
target_revision="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT version_num FROM alembic_version')"
if [[ "${source_revision}" != "${target_revision}" ]]; then
  echo "verification failed: Alembic revisions differ" >&2
  exit 1
fi

invalid_indexes="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_index WHERE NOT indisvalid OR NOT indisready")"
if [[ "${invalid_indexes}" != "0" ]]; then
  echo "verification failed: ${invalid_indexes} invalid or unready index(es)" >&2
  exit 1
fi

unvalidated_constraints="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT count(*) FROM pg_constraint WHERE connamespace = 'public'::regnamespace AND NOT convalidated")"
if [[ "${unvalidated_constraints}" != "0" ]]; then
  echo "verification failed: ${unvalidated_constraints} unvalidated constraint(s)" >&2
  exit 1
fi

table_total="$(wc -l <"${verification_dir}/target-counts.tsv" | tr -d ' ')"
echo "database copy verified: ${table_total} public table counts/content fingerprints, sequences, constraints, indexes, and Alembic revision match"
