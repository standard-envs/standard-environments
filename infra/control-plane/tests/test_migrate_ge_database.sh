#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
cutover="${repo_root}/infra/control-plane/scripts/migrate_ge_database.sh"
test_dir="$(mktemp -d "${TMPDIR:-/tmp}/ge-cloud-sql-cutover-test.XXXXXX")"
trap 'rm -rf "${test_dir}"' EXIT

run_failure() {
  local expected="$1"
  shift
  local exit_code=0
  env "$@" "${cutover}" >"${test_dir}/stdout" 2>"${test_dir}/stderr" || exit_code=$?
  if [[ "${exit_code}" != "2" ]]; then
    echo "expected exit 2, received ${exit_code}" >&2
    return 1
  fi
  grep -Fq "${expected}" "${test_dir}/stderr"
}

run_failure "missing required environment variable: SOURCE_DATABASE_URL" \
  SOURCE_DATABASE_URL=

common_env=(
  SOURCE_DATABASE_URL=postgresql://source.invalid/ge
  TARGET_DATABASE_URL=postgresql://target.invalid/ge
  TARGET_API_DATABASE_URL=postgresql+asyncpg://target.invalid/ge
  GE_DB_RUNTIME_USER=ge-runtime@example.iam
  GE_DB_MIGRATOR_USER=ge-migrator@example.iam
)

run_failure "refusing destructive cutover" "${common_env[@]}"
run_failure "source and target database URLs must differ" \
  SOURCE_DATABASE_URL=postgresql://same.invalid/ge \
  TARGET_DATABASE_URL=postgresql://same.invalid/ge \
  TARGET_API_DATABASE_URL=postgresql+asyncpg://same.invalid/ge \
  GE_DB_RUNTIME_USER=ge-runtime@example.iam \
  GE_DB_MIGRATOR_USER=ge-migrator@example.iam \
  GE_DB_CUTOVER_CONFIRM=replace-ge-dev-target

terraform() {
  local last=""
  for last in "$@"; do :; done
  case "${last}" in
    runtime_database_user) printf '%s\n' 'ge-dev-runtime@example.iam' ;;
    migrator_database_user) printf '%s\n' 'ge-dev-migrator@example.iam' ;;
    *) return 1 ;;
  esac
}
export -f terraform
database_env="$(GE_CLOUD_SQL_PROXY_PORT=6000 \
  "${repo_root}/infra/control-plane/scripts/print_database_env.sh")"
grep -Fq 'GE_CLOUD_SQL_PROXY_PORT=6000' <<<"${database_env}"
grep -Fq 'ge-dev-migrator%40example.iam@127.0.0.1:6000/ge' <<<"${database_env}"
grep -Fq 'ge-dev-runtime%40example.iam@127.0.0.1:6000/ge' <<<"${database_env}"

echo "cutover guard tests passed"
