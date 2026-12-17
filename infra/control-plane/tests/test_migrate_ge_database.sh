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
space_socket_root="${proxy_socket_root}/a'\\ b"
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
  find "${proxy_socket_root}" -depth -delete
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
GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity" \
GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" \
  bind_ge_dev_target cutover
[[ "${TARGET_DATABASE_URL}" == *"host='${proxy_socket_dir}' dbname=ge user='ge-dev-migrator@example.iam'" ]]
[[ "${TARGET_API_DATABASE_URL}" == *'ge-dev-migrator%40example.iam@/ge?host='* ]]

cat >"${test_dir}/bin/psql" <<'SH'
#!/usr/bin/env python3
import sys

conninfo = sys.argv[1]
i = 0
n = len(conninfo)
fields = {}
while i < n:
    while i < n and conninfo[i].isspace():
        i += 1
    if i >= n:
        break
    eq = conninfo.find("=", i)
    if eq == -1 or any(ch.isspace() for ch in conninfo[i:eq]):
        print(f'psql: error: missing "=" in connection info string: {conninfo[i:]}', file=sys.stderr)
        raise SystemExit(2)
    key = conninfo[i:eq]
    i = eq + 1
    if i < n and conninfo[i] == "'":
        i += 1
        val = []
        while i < n and conninfo[i] != "'":
            if conninfo[i] == "\\" and i + 1 < n:
                i += 1
            val.append(conninfo[i])
            i += 1
        if i >= n or conninfo[i] != "'":
            print("psql: error: unterminated quoted string", file=sys.stderr)
            raise SystemExit(2)
        i += 1
        fields[key] = "".join(val)
    else:
        start = i
        while i < n and not conninfo[i].isspace():
            i += 1
        fields[key] = conninfo[start:i]
print(f"{fields.get('host', '')}\t{fields.get('dbname', '')}\t{fields.get('user', '')}")
SH
chmod +x "${test_dir}/bin/psql"

printf 'GE_CLOUD_SQL_PROXY_PID=%q\nGE_CLOUD_SQL_PROXY_INSTANCE=%q\nGE_CLOUD_SQL_PROXY_SOCKET_ROOT=%q\n' \
  4242 general-envs-poc-20260824:us-east1:ge-dev-pg "${space_socket_root}" >"${test_dir}/space-proxy.identity"
chmod 600 "${test_dir}/space-proxy.identity"
GE_TEST_PROXY_SOCKET_ROOT="${space_socket_root}" \
GE_DB_PROXY_IDENTITY_FILE="${test_dir}/space-proxy.identity" \
GE_DB_TARGET_IDENTITY_FILE="${test_dir}/target.env" \
  bind_ge_dev_target cutover
export GE_TEST_PROXY_SOCKET_ROOT="${proxy_socket_root}"
parsed_conninfo="$(PATH="${test_dir}/bin:${PATH}" psql "${TARGET_DATABASE_URL}")"
[[ "${parsed_conninfo}" == "${space_socket_dir}"$'\t'"ge"$'\t'"ge-dev-migrator@example.iam" ]]
python3 - "${TARGET_API_DATABASE_URL}" "${space_socket_dir}" <<'PY'
import sys
from urllib.parse import parse_qs, urlsplit

api_url, expected_socket_dir = sys.argv[1:]
assert parse_qs(urlsplit(api_url).query).get("host") == [expected_socket_dir]
PY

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

echo "cutover guard tests passed"
