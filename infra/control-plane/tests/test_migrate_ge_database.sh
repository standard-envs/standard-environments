#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cutover="${repo_root}/infra/control-plane/scripts/migrate_ge_database.sh"
verify="${repo_root}/infra/control-plane/scripts/verify_database_copy.sh"
rollback="${repo_root}/infra/control-plane/scripts/restore_database_snapshot.sh"
test_dir="$(mktemp -d "${TMPDIR:-/tmp}/ge-cloud-sql-cutover-test.XXXXXX")"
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
    instance_connection_name) printf '%s\n' 'example:us-east1:ge-dev-pg' ;;
    runtime_database_user) printf '%s\n' 'ge-dev-runtime@example.iam' ;;
    migrator_database_user) printf '%s\n' 'ge-dev-migrator@example.iam' ;;
    *) return 1 ;;
  esac
}
export -f terraform

ps() {
  printf '%s\n' 'cloud-sql-proxy --port 6000 example:us-east1:ge-dev-pg'
}
export -f ps

printf '%s %s %s\n' 4242 example:us-east1:ge-dev-pg 6000 >"${test_dir}/proxy.identity"
source "${repo_root}/infra/control-plane/scripts/database_target.sh"
GE_DB_PROXY_IDENTITY_FILE="${test_dir}/proxy.identity" \
GE_CLOUD_SQL_PROXY_PORT=6000 \
  bind_ge_dev_target cutover
[[ "${TARGET_DATABASE_URL}" == *'port=6000 dbname=ge user=ge-dev-migrator@example.iam' ]]
[[ "${TARGET_API_DATABASE_URL}" == *'ge-dev-migrator%40example.iam@127.0.0.1:6000/ge' ]]

database_env="$(GE_CLOUD_SQL_PROXY_PORT=6000 \
  "${repo_root}/infra/control-plane/scripts/print_database_env.sh")"
grep -Fq 'GE_CLOUD_SQL_PROXY_PORT=6000' <<<"${database_env}"
grep -Fq 'ge-dev-migrator%40example.iam@127.0.0.1:6000/ge' <<<"${database_env}"
grep -Fq 'ge-dev-runtime%40example.iam@127.0.0.1:6000/ge' <<<"${database_env}"

runtime_env="$(GE_DB_ENV_MODE=runtime \
  "${repo_root}/infra/control-plane/scripts/print_database_env.sh")"
grep -Fq 'GE_API_DATABASE_URL=' <<<"${runtime_env}"
if grep -Fq 'TARGET_DATABASE_URL=' <<<"${runtime_env}"; then
  echo "runtime environment exposed the migrator connection" >&2
  exit 1
fi

echo "cutover guard tests passed"
