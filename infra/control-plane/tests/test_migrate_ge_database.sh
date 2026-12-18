#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cutover="${repo_root}/infra/control-plane/scripts/migrate_ge_database.sh"
verify="${repo_root}/infra/control-plane/scripts/verify_database_copy.sh"
rollback="${repo_root}/infra/control-plane/scripts/restore_database_snapshot.sh"
prepare="${repo_root}/infra/control-plane/scripts/prepare_database_target.sh"
scratch_root="${GE_DB_TEST_SCRATCH_ROOT:-${HOME}/.cache/ge-db-test}"
mkdir -p "${scratch_root}"
test_dir="$(mktemp -d "${scratch_root}/cutover-test.XXXXXX")"
trap 'find "${test_dir}" -depth -delete' EXIT

run_script_failure() {
  local script="$1"
  local expected="$2"
  shift 2
  local exit_code=0
  env "$@" "${script}" >"${test_dir}/stdout" 2>"${test_dir}/stderr" || exit_code=$?
  if [[ "${exit_code}" != "2" ]]; then
    echo "expected exit 2, received ${exit_code}" >&2
    return 1
  fi
  grep -Fq "${expected}" "${test_dir}/stderr"
}

run_failure() {
  run_script_failure "${cutover}" "$@"
}

run_failure "missing required environment variable: SOURCE_DATABASE_URL" \
  SOURCE_DATABASE_URL=
run_failure "SOURCE_DATABASE_URL must be a password-free PostgreSQL URI" \
  SOURCE_DATABASE_URL=postgresql://operator:secret@source.invalid/ge
run_failure "SOURCE_DATABASE_URL must be a password-free PostgreSQL URI" \
  'SOURCE_DATABASE_URL=postgresql://operator@source.invalid/ge?password=secret'

common_env=(
  SOURCE_DATABASE_URL=postgresql://source.invalid/ge
  TARGET_DATABASE_URL=postgresql://target.invalid/ge
  GE_DB_RUNTIME_USER=ge-runtime@example.iam
  GE_DB_MIGRATOR_USER=ge-migrator@example.iam
  GE_DB_ALLOW_LOCAL_TEST_TARGET=local-integration-test
)

run_failure "refusing destructive cutover" "${common_env[@]}"
run_failure "missing required environment variable: GE_DB_CUTOVER_ARTIFACT_ROOT" \
  "${common_env[@]}" \
  GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target

run_failure "refusing local integration target" \
  "${common_env[@]}" \
  GE_DB_LOCAL_TEST_CLUSTER_ROOT="${test_dir}" \
  GE_DB_CUTOVER_ARTIFACT_ROOT="${test_dir}" \
  GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target

run_failure "GE_DB_CUTOVER_ARTIFACT_ROOT must be outside the repository" \
  "${common_env[@]}" \
  GE_DB_CUTOVER_ARTIFACT_ROOT="${repo_root}" \
  GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target

run_script_failure "${verify}" \
  "missing required environment variable: SOURCE_DATABASE_URL" \
  SOURCE_DATABASE_URL=
run_script_failure "${verify}" \
  "source and target database URLs must differ" \
  SOURCE_DATABASE_URL=postgresql://same.invalid/ge \
  TARGET_DATABASE_URL=postgresql://same.invalid/ge

# Answer verify's reads without a database and keep each piped query it sends.
mkdir -p "${test_dir}/fake-psql" "${test_dir}/psql-queries"
cat >"${test_dir}/fake-psql/psql" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
query="" previous=""
for argument in "$@"; do
  [[ "${previous}" == "-c" ]] && query="${argument}"
  previous="${argument}"
done
case "${query}" in
  "") count="$(find "${GE_TEST_PSQL_QUERIES}" -name '*.sql' | wc -l | tr -d ' ')"
    cat >"${GE_TEST_PSQL_QUERIES}/$((count + 1)).sql" ;;
  'SHOW data_directory') printf '%s\n' "${GE_DB_LOCAL_TEST_CLUSTER_ROOT}" ;;
  *data_directory*) printf '%s\t%s\n' "${GE_DB_LOCAL_TEST_CLUSTER_ROOT}" "$1" ;;
  *alembic_version*) printf '%s\n' head ;;
  *) printf '%s\n' 0 ;;
esac
SH
chmod +x "${test_dir}/fake-psql/psql"
PATH="${test_dir}/fake-psql:${PATH}" \
  GE_TEST_PSQL_QUERIES="${test_dir}/psql-queries" \
  SOURCE_DATABASE_URL=postgresql://ge-migrator@127.0.0.1/ge_source \
  TARGET_DATABASE_URL=postgresql://ge-migrator@127.0.0.1/ge \
  GE_DB_RUNTIME_USER=ge-runtime@example.iam \
  GE_DB_MIGRATOR_USER=ge-migrator@example.iam \
  GE_DB_ALLOW_LOCAL_TEST_TARGET=local-integration-test \
  GE_DB_LOCAL_TEST_CLUSTER_ROOT="${test_dir}" \
  GE_DB_VERIFY_SCRATCH_ROOT="${test_dir}" \
  "${verify}" >"${test_dir}/verify.stdout"
# Review, shown invalid: no test may use a database (CLAUDE.md Tests 5), so this pins the
# fingerprint query's text; PostgreSQL runs it only in a real copy check.
for fingerprint_query in "${test_dir}/psql-queries/1.sql" "${test_dir}/psql-queries/2.sql"; do
  if ! grep -Fq "md5(convert_to(row_to_json(source_row)::text, 'UTF8'))" "${fingerprint_query}"; then
    echo "row fingerprints must hash UTF-8 text so source and target encodings compare equal" >&2
    exit 1
  fi
done
for session_query in \
  "${test_dir}/psql-queries/1.sql" \
  "${test_dir}/psql-queries/2.sql" \
  "${test_dir}/psql-queries/3.sql" \
  "${test_dir}/psql-queries/4.sql"; do
  if ! grep -Fq "SET client_encoding TO 'UTF8';" "${session_query}"; then
    echo "table and sequence verification sessions must set client_encoding to UTF8" >&2
    exit 1
  fi
done

touch "${test_dir}/target-before.dump"
run_script_failure "${rollback}" \
  "refusing rollback" \
  TARGET_DATABASE_URL=postgresql://target.invalid/ge \
  GE_DB_ALLOW_LOCAL_TEST_TARGET=local-integration-test \
  GE_DB_LOCAL_TEST_CLUSTER_ROOT="${test_dir}" \
  GE_DB_ROLLBACK_DUMP="${test_dir}/target-before.dump"
run_script_failure "${rollback}" \
  "rollback dump is not readable" \
  TARGET_DATABASE_URL=postgresql://target.invalid/ge \
  GE_DB_ALLOW_LOCAL_TEST_TARGET=local-integration-test \
  GE_DB_LOCAL_TEST_CLUSTER_ROOT="${test_dir}" \
  GE_DB_ROLLBACK_DUMP="${test_dir}/absent.dump" \
  GE_DB_ROLLBACK_CONFIRM=restore-ge-dev-target

terraform() {
  local last=""
  for last in "$@"; do :; done
  case "${last}" in
    instance_connection_name) printf '%s\n' 'general-envs-poc-20260824:us-east1:ge-dev-pg' ;;
    runtime_database_user) printf '%s\n' 'ge-dev-runtime@example.iam' ;;
    migrator_database_user) printf '%s\n' 'ge-dev-migrator@example.iam' ;;
    runtime_service_account) printf '%s\n' 'ge-dev-runtime@example.iam.gserviceaccount.com' ;;
    migrator_service_account) printf '%s\n' 'ge-dev-migrator@example.iam.gserviceaccount.com' ;;
    *) return 1 ;;
  esac
}
export -f terraform

ps() {
  printf '%s\n' "cloud-sql-proxy --unix-socket ${GE_TEST_PROXY_SOCKET_ROOT} --auto-iam-authn general-envs-poc-20260824:us-east1:ge-dev-pg"
}
export -f ps

GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" "${prepare}" >/dev/null
chmod 600 "${test_dir}/target.env"

mkdir -p "${test_dir}/bin"
cat >"${test_dir}/bin/terraform" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
last=""
for last in "$@"; do :; done
if [[ "${last}" == "${GE_TEST_FAIL_TF_OUTPUT:-}" ]]; then
  exit 1
fi
case "${last}" in
  instance_connection_name) printf '%s\n' 'general-envs-poc-20260824:us-east1:ge-dev-pg' ;;
  runtime_database_user) printf '%s\n' 'ge-dev-runtime@example.iam' ;;
  migrator_database_user) printf '%s\n' 'ge-dev-migrator@example.iam' ;;
  runtime_service_account) printf '%s\n' 'ge-dev-runtime@example.iam.gserviceaccount.com' ;;
  migrator_service_account) printf '%s\n' 'ge-dev-migrator@example.iam.gserviceaccount.com' ;;
  *) exit 1 ;;
esac
SH
chmod +x "${test_dir}/bin/terraform"

printf '%s\n' 'GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME=sentinel-keep' >"${test_dir}/preserve-target.env"
chmod 600 "${test_dir}/preserve-target.env"
partial_prepare_exit=0
(
  unset -f terraform
  PATH="${test_dir}/bin:${PATH}" \
  GE_TEST_FAIL_TF_OUTPUT=migrator_service_account \
  GE_DB_TARGET_IDENTITY_FILE="${test_dir}/preserve-target.env" \
    "${prepare}"
) >"${test_dir}/partial-prepare.stdout" 2>"${test_dir}/partial-prepare.stderr" || partial_prepare_exit=$?
if [[ "${partial_prepare_exit}" == "0" ]]; then
  echo "prepare_database_target.sh succeeded despite failing terraform output" >&2
  exit 1
fi
if [[ "$(cat "${test_dir}/preserve-target.env")" != "GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME=sentinel-keep" ]]; then
  cat "${test_dir}/preserve-target.env" >&2
  echo "prepare_database_target.sh overwrote existing identity file on failed lookup" >&2
  exit 1
fi

terraform() {
  echo "Terraform state was read after target preparation" >&2
  return 99
}
export -f terraform
# Its own short folder: libpq refuses socket paths over 103 bytes.
mkdir -p "${HOME}/.cache"
proxy_socket_root="$(mktemp -d "${HOME}/.cache/ge-pt.XXXXXX")"
proxy_socket_dir="${proxy_socket_root}/general-envs-poc-20260824:us-east1:ge-dev-pg"
space_socket_root="$(mktemp -d "${HOME}/.cache/g' \\.XXXXXX")"
space_socket_dir="${space_socket_root}/general-envs-poc-20260824:us-east1:ge-dev-pg"
mkdir -m 700 -p "${proxy_socket_dir}" "${space_socket_dir}"
python3 - "${proxy_socket_dir}/.s.PGSQL.5432" "${space_socket_dir}/.s.PGSQL.5432" <<'PY' &
import socket
import sys
import time

socks = []
for path in sys.argv[1:]:
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(path)
    socks.append(sock)
time.sleep(60)
PY
socket_pid=$!
cleanup() {
  kill "${socket_pid}" >/dev/null 2>&1 || true
  wait "${socket_pid}" >/dev/null 2>&1 || true
  find "${proxy_socket_root}" "${space_socket_root}" -depth -delete
  find "${test_dir}" -depth -delete
}
trap cleanup EXIT
for _ in {1..50}; do
  [[ -S "${proxy_socket_dir}/.s.PGSQL.5432" && -S "${space_socket_dir}/.s.PGSQL.5432" ]] && break
  sleep 0.02
done
export GE_TEST_PROXY_SOCKET_ROOT="${proxy_socket_root}"
printf 'GE_CLOUD_SQL_PROXY_PID=%q\nGE_CLOUD_SQL_PROXY_INSTANCE=%q\nGE_CLOUD_SQL_PROXY_SOCKET_ROOT=%q\n' \
  4242 general-envs-poc-20260824:us-east1:ge-dev-pg "${proxy_socket_root}" >"${test_dir}/proxy.identity"
chmod 600 "${test_dir}/proxy.identity"
require_env() {
  local name="$1"
  [[ -n "${!name:-}" ]]
}
source "${repo_root}/infra/control-plane/scripts/database_target.sh"

printf 'GE_CLOUD_SQL_PROXY_PID=%q\nGE_CLOUD_SQL_PROXY_INSTANCE=%q\nGE_CLOUD_SQL_PROXY_SOCKET_ROOT=%q\n' \
  4242 general-envs-poc-20260824:us-east1:ge-dev-pg "${space_socket_root}" >"${test_dir}/space-proxy.identity"
chmod 600 "${test_dir}/space-proxy.identity"
GE_TEST_PROXY_SOCKET_ROOT="${space_socket_root}" \
GE_DB_PROXY_IDENTITY_FILE="${test_dir}/space-proxy.identity" \
GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" \
  bind_ge_dev_target cutover
export GE_TEST_PROXY_SOCKET_ROOT="${proxy_socket_root}"
uv --project "${repo_root}" run --no-sync python - "${TARGET_DATABASE_URL}" "${space_socket_dir}" <<'PY'
import sys
import psycopg.conninfo

conninfo, expected_socket_dir = sys.argv[1:]
parsed = psycopg.conninfo.conninfo_to_dict(conninfo)
assert parsed.get("host") == expected_socket_dir, parsed
assert parsed.get("dbname") == "ge", parsed
assert parsed.get("user") == "ge-dev-migrator@example.iam", parsed
PY
python3 - "${TARGET_API_DATABASE_URL}" "${space_socket_dir}" <<'PY'
import sys
from urllib.parse import parse_qs, urlsplit

api_url, expected_socket_dir = sys.argv[1:]
assert parse_qs(urlsplit(api_url).query).get("host") == [expected_socket_dir]
PY

GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity" \
GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" \
  bind_ge_dev_target cutover
[[ "${TARGET_DATABASE_URL}" == *"host='${proxy_socket_dir}' dbname=ge user='ge-dev-migrator@example.iam'" ]]
[[ "${TARGET_API_DATABASE_URL}" == *'ge-dev-migrator%40example.iam@/ge?host='* ]]

sed 's/general-envs-poc-20260824/other-project/' "${test_dir}/target.env" >"${test_dir}/wrong-target.env"
chmod 600 "${test_dir}/wrong-target.env"
wrong_target_exit=0
(
  GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity" \
  GE_DB_TARGET_IDENTITY_FILE="${test_dir}/wrong-target.env" \
    bind_ge_dev_target cutover
) >"${test_dir}/wrong-target.stdout" 2>"${test_dir}/wrong-target.stderr" || wrong_target_exit=$?
if [[ "${wrong_target_exit}" != "2" ]] \
  || ! grep -Fq 'expected general-envs-poc-20260824:us-east1:ge-dev-pg' "${test_dir}/wrong-target.stderr"; then
  cat "${test_dir}/wrong-target.stderr" >&2
  echo "cutover accepted an identically named instance from another project" >&2
  exit 1
fi

database_env="$(GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity" \
  GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" \
  "${repo_root}/infra/control-plane/scripts/print_database_env.sh")"
grep -Fq 'GE_CLOUD_SQL_PROXY_SOCKET_ROOT=' <<<"${database_env}"
grep -Fq 'ge-dev-migrator%40example.iam@/ge' <<<"${database_env}"
grep -Fq 'ge-dev-runtime%40example.iam@/ge' <<<"${database_env}"

runtime_env="$(GE_DB_ENV_MODE=runtime \
  GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity" \
  GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" \
  "${repo_root}/infra/control-plane/scripts/print_database_env.sh")"
grep -Fq 'GE_API_DATABASE_URL=' <<<"${runtime_env}"
if grep -Fq 'TARGET_DATABASE_URL=' <<<"${runtime_env}"; then
  echo "runtime environment exposed the migrator connection" >&2
  exit 1
fi

# Check the first local probe, proxy users and the shell evaluating the printed commands.
leaks=0
for binding in local cutover verification rollback all migrator runtime; do
  (
    export PGHOSTADDR=192.0.2.1 PGSERVICE=other PGSERVICEFILE=other.conf PGPORT=6543
    export GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity"
    export GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env"
    case "${binding}" in
      local)
        # Stand in for SHOW data_directory and record the connection environment.
        psql() {
          printf '%s' "${PGHOSTADDR-}${PGSERVICE-}${PGSERVICEFILE-}${PGPORT-}" >"${test_dir}/probe"
          echo "${test_dir}/cluster"
        }
        mkdir "${test_dir}/cluster"
        GE_DB_ALLOW_LOCAL_TEST_TARGET=local-integration-test GE_DB_LOCAL_TEST_CLUSTER_ROOT="${test_dir}" \
          TARGET_DATABASE_URL=postgresql://tester@localhost:6544/ge bind_ge_dev_target verification
        [[ -f "${test_dir}/probe" && ! -s "${test_dir}/probe" ]] || exit 1
        ;;
      cutover|verification|rollback) bind_ge_dev_target "${binding}" ;;
      *)
        commands="$(GE_DB_ENV_MODE="${binding}" "${repo_root}/infra/control-plane/scripts/print_database_env.sh")" || exit 1
        eval "${commands}"
        ;;
    esac
    [[ -z "${PGHOSTADDR-}${PGSERVICE-}${PGSERVICEFILE-}${PGPORT-}" ]]
  ) || {
    echo "inherited libpq destination in ${binding}" >&2
    leaks=1
  }
done
((leaks == 0))

# Model the transaction boundaries PostgreSQL 18 emits for a large object before an index.
pg_restore() {
  local single=false
  [[ " $* " == *" --single-transaction "* ]] && single=true
  "${single}" && echo 'BEGIN;'
  echo 'CREATE TABLE public.probe (id integer);'
  "${single}" || echo 'BEGIN;'
  echo 'SELECT pg_catalog.lo_open(24001, 131072);'
  echo 'SELECT pg_catalog.lo_close(0);'
  "${single}" || echo 'COMMIT;'
  [[ "$1" != broken.dump ]] || return 1
  echo 'CREATE UNIQUE INDEX probe_key ON public.probe (id);'
  if "${single}"; then echo 'COMMIT;'; fi
}

# Capture what the helper sends to the target without opening a database.
psql() {
  cat >"${test_dir}/restore.sql"
}

restore_public_archive_atomically complete.dump
if ! awk '
  /^BEGIN;/ { active = 1 }
  /^DROP SCHEMA public / { dropped = active }
  /^CREATE SCHEMA public;/ { replaced = dropped && active }
  /^CREATE UNIQUE INDEX / { indexed = replaced && active }
  /^COMMIT;/ { commits++; active = 0 }
  END { exit !(indexed && commits == 1 && !active) }
' "${test_dir}/restore.sql"; then
  echo "schema replacement and index creation must commit together" >&2
  cat "${test_dir}/restore.sql" >&2
  exit 1
fi
if restore_public_archive_atomically broken.dump || grep -q '^COMMIT;' "${test_dir}/restore.sql"; then
  echo "incomplete archive succeeded or committed a partial restore" >&2
  exit 1
fi

echo "cutover guard tests passed"
