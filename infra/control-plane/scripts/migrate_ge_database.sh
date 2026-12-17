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

for command_name in pg_dump pg_restore psql uv; do
  if ! command -v "${command_name}" >/dev/null 2>&1; then
    echo "required command is unavailable: ${command_name}" >&2
    exit 2
  fi
done

require_env SOURCE_DATABASE_URL

if ! python3 - "${SOURCE_DATABASE_URL}" <<'PY'
import sys
from urllib.parse import parse_qsl, urlsplit

try:
    parsed = urlsplit(sys.argv[1])
except ValueError:
    raise SystemExit(1)
query_has_password = any(
    key.casefold() == "password"
    for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
)
# The offline cutover uses a local source. This check keeps passwords out of pg_dump arguments.
# libpq ignores sslmode for Unix sockets. Code rule 14 precludes adding a source TLS gate here.
if parsed.scheme not in {"postgres", "postgresql"} or parsed.password is not None or query_has_password:
    raise SystemExit(1)
PY
then
  echo "SOURCE_DATABASE_URL must be a password-free PostgreSQL URI; use peer/IAM auth or a protected PGPASSFILE" >&2
  exit 2
fi
if [[ -n "${PGPASSFILE:-}" ]] && ! python3 - "${PGPASSFILE}" <<'PY'
import os
import stat
import sys

try:
    details = os.stat(sys.argv[1])
except OSError:
    raise SystemExit(1)
if (
    not stat.S_ISREG(details.st_mode)
    or details.st_uid != os.getuid()
    or stat.S_IMODE(details.st_mode) & 0o077
    or not os.access(sys.argv[1], os.R_OK)
):
    raise SystemExit(1)
PY
then
  echo "PGPASSFILE must be a readable regular file owned by the current user with mode 600" >&2
  exit 2
fi

if [[ "${GE_DB_CUTOVER_CONFIRM:-}" != "replace-ge-dev-target" ]]; then
  echo "refusing destructive cutover: set GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target" >&2
  exit 2
fi

require_env GE_DB_CUTOVER_ARTIFACT_ROOT
if [[ ! -d "${GE_DB_CUTOVER_ARTIFACT_ROOT}" || "${GE_DB_CUTOVER_ARTIFACT_ROOT}" != /* ]]; then
  echo "GE_DB_CUTOVER_ARTIFACT_ROOT must be an existing absolute directory" >&2
  exit 2
fi
artifact_root="$(cd "${GE_DB_CUTOVER_ARTIFACT_ROOT}" && pwd -P)"
if [[ "${artifact_root}/" == "${repo_root}/"* ]]; then
  echo "GE_DB_CUTOVER_ARTIFACT_ROOT must be outside the repository" >&2
  exit 2
fi

source "${repo_root}/infra/control-plane/scripts/database_target.sh"
bind_ge_dev_target cutover

if [[ "${GE_DB_LOCAL_TEST_TARGET_ACTIVE}" != "true" && "${GE_DB_ARTIFACT_ROOT_CONFIRMED_ENCRYPTED:-}" != "1" ]]; then
  echo "refusing database dumps: attest encrypted artifact storage with GE_DB_ARTIFACT_ROOT_CONFIRMED_ENCRYPTED=1" >&2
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
target_user="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SELECT current_user')"
assert_distinct_databases "${SOURCE_DATABASE_URL}" "${TARGET_DATABASE_URL}"
if [[ "${target_database}" != "ge" ]]; then
  echo "refusing target database '${target_database}'; expected ge" >&2
  exit 2
fi
if [[ "${target_user}" != "${GE_DB_MIGRATOR_USER}" ]]; then
  echo "refusing target user '${target_user}'; expected ${GE_DB_MIGRATOR_USER}" >&2
  exit 2
fi
source_locale_identity="$(database_locale_identity "${SOURCE_DATABASE_URL}")"
target_locale_identity="$(database_locale_identity "${TARGET_DATABASE_URL}")"
if [[ "${source_locale_identity}" != "${target_locale_identity}" ]]; then
  echo "refusing cutover: source and target database locale/provider settings differ" >&2
  echo "source: ${source_locale_identity}" >&2
  echo "target: ${target_locale_identity}" >&2
  exit 2
fi
assert_target_destructive_privileges

pg_dump_version="$(pg_dump --version)"
pg_restore_version="$(pg_restore --version)"
if [[ ! "${pg_dump_version}" =~ ([0-9]+)\.[0-9]+ ]]; then
  echo "cannot parse pg_dump version: ${pg_dump_version}" >&2
  exit 2
fi
pg_dump_major="${BASH_REMATCH[1]}"
if [[ ! "${pg_restore_version}" =~ ([0-9]+)\.[0-9]+ ]]; then
  echo "cannot parse pg_restore version: ${pg_restore_version}" >&2
  exit 2
fi
pg_restore_major="${BASH_REMATCH[1]}"
source_server_major="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  'SELECT current_setting('\''server_version_num'\'')::integer / 10000')"
target_server_major="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  'SELECT current_setting('\''server_version_num'\'')::integer / 10000')"
if ((source_server_major > target_server_major)); then
  echo "refusing cutover: source PostgreSQL ${source_server_major} is newer than target ${target_server_major}" >&2
  exit 2
fi
if ((pg_dump_major != target_server_major || pg_restore_major != target_server_major)); then
  echo "refusing cutover: pg_dump and pg_restore must match target PostgreSQL major ${target_server_major}" >&2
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

cutover_dir="$(mktemp -d "${GE_DB_CUTOVER_ARTIFACT_ROOT%/}/ge-cloud-sql-cutover.XXXXXX")"
chmod 700 "${cutover_dir}"
source_dump="${cutover_dir}/source.dump"
target_rollback_dump="${cutover_dir}/target-before.dump"
source_fence_record="${cutover_dir}/source-fence.env"
cutover_succeeded=false
source_fenced=false
source_connection_limit=""
source_read_only_setting=""

cleanup() {
  local original_status=$?
  local fence_release_failed=false
  if [[ "${source_fenced}" == "true" ]]; then
    if ! PGOPTIONS='-c default_transaction_read_only=off' \
      psql "${SOURCE_DATABASE_URL}" -X -v ON_ERROR_STOP=1 \
        -v source_connection_limit="${source_connection_limit}" \
        -v source_read_only_setting="${source_read_only_setting}" >/dev/null <<'SQL'
SELECT CASE
  WHEN :'source_read_only_setting' = ''
    THEN format('ALTER DATABASE %I RESET default_transaction_read_only', current_database())
  ELSE format(
    'ALTER DATABASE %I SET default_transaction_read_only = %L',
    current_database(),
    :'source_read_only_setting'
  )
END \gexec
SELECT format('ALTER DATABASE %I CONNECTION LIMIT %s', current_database(), :'source_connection_limit') \gexec
SQL
    then
      echo "error: source write fence could not be released; recovery record retained at ${source_fence_record}" >&2
      fence_release_failed=true
    else
      source_fenced=false
    fi
  fi
  if [[ "${cutover_succeeded}" == "true" && "${fence_release_failed}" == "false" \
    && "${DELETE_CUTOVER_DUMPS_AFTER_SUCCESS:-0}" == "1" ]]; then
    rm -f "${source_dump}" "${target_rollback_dump}" "${source_fence_record}"
    rmdir "${cutover_dir}"
  else
    echo "cutover artifacts retained at ${cutover_dir}" >&2
  fi
  trap - EXIT
  if [[ "${fence_release_failed}" == "true" ]]; then
    exit 1
  fi
  exit "${original_status}"
}
trap cleanup EXIT

echo "fencing source database writes"
source_is_superuser="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  'SELECT rolsuper FROM pg_roles WHERE rolname = current_user')"
if [[ "${source_is_superuser}" != "t" ]]; then
  echo "refusing cutover: source fence requires a privileged offline dump connection" >&2
  exit 2
fi
source_connection_limit="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  'SELECT datconnlimit FROM pg_database WHERE datname = current_database()')"
source_read_only_setting="$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 <<'SQL'
SELECT COALESCE((
  SELECT split_part(setting, '=', 2)
  FROM pg_db_role_setting
  CROSS JOIN LATERAL unnest(setconfig) AS setting
  WHERE setdatabase = (SELECT oid FROM pg_database WHERE datname = current_database())
    AND setrole = 0
    AND setting LIKE 'default_transaction_read_only=%'
), '');
SQL
)"
printf 'SOURCE_DATABASE=%q\nSOURCE_CONNECTION_LIMIT=%q\nSOURCE_DEFAULT_TRANSACTION_READ_ONLY=%q\n' \
  "${source_database}" "${source_connection_limit}" "${source_read_only_setting:-unset}" >"${source_fence_record}"
chmod 600 "${source_fence_record}"
source_fenced=true
psql "${SOURCE_DATABASE_URL}" -X -v ON_ERROR_STOP=1 >/dev/null <<'SQL'
SELECT format('ALTER DATABASE %I SET default_transaction_read_only = on', current_database()) \gexec
SELECT format('ALTER DATABASE %I CONNECTION LIMIT 0', current_database()) \gexec
SQL
psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
  "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()" >/dev/null
if [[ "$(psql "${SOURCE_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SHOW default_transaction_read_only')" != "on" ]]; then
  echo "refusing cutover: source write fence is not active" >&2
  exit 2
fi
if [[ "${GE_DB_LOCAL_TEST_TARGET_ACTIVE}" == "true" && -n "${GE_DB_SOURCE_FENCE_PROBE_URL:-}" ]]; then
  if psql "${GE_DB_SOURCE_FENCE_PROBE_URL}" -X -v ON_ERROR_STOP=1 \
    -c 'SET default_transaction_read_only = off' \
    -c "INSERT INTO cutover_probe (payload) VALUES ('fence failed')" >/dev/null 2>&1; then
    echo "refusing cutover: source write fence admitted a non-privileged writer" >&2
    exit 2
  fi
fi

echo "fencing target runtime connections"
fence_target_runtime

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
restore_public_archive_atomically "${source_dump}"

echo "applying the repository Alembic head"
(
  cd "${repo_root}/services/api"
  GE_API_DATABASE_URL="${TARGET_API_DATABASE_URL}" uv run alembic upgrade head
  GE_API_DATABASE_URL="${TARGET_API_DATABASE_URL}" uv run alembic current
)

echo "verifying restored data and schema state"
SOURCE_DATABASE_URL="${SOURCE_DATABASE_URL}" \
  TARGET_DATABASE_URL="${TARGET_DATABASE_URL}" \
  GE_DB_VERIFY_SCRATCH_ROOT="${cutover_dir}" \
  "${repo_root}/infra/control-plane/scripts/verify_database_copy.sh"

echo "granting runtime DML privileges after verification"
psql "${TARGET_DATABASE_URL}" -X \
  -v ON_ERROR_STOP=1 \
  -v database_name="${target_database}" \
  -v runtime_user="${GE_DB_RUNTIME_USER}" \
  -v migrator_user="${GE_DB_MIGRATOR_USER}" \
  -f "${repo_root}/infra/control-plane/scripts/grant_runtime.sql"

cutover_succeeded=true
if [[ "${DELETE_CUTOVER_DUMPS_AFTER_SUCCESS:-0}" == "1" ]]; then
  echo "cutover verified; protected dumps will be deleted"
else
  echo "cutover verified; rollback snapshot is ${target_rollback_dump}"
fi
