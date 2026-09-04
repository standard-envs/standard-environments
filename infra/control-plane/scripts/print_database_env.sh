#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
terraform_root="${repo_root}/infra/control-plane/dev"
proxy_port="${GE_CLOUD_SQL_PROXY_PORT:-55432}"
runtime_user="$(terraform -chdir="${terraform_root}" output -raw runtime_database_user)"
migrator_user="$(terraform -chdir="${terraform_root}" output -raw migrator_database_user)"
runtime_user_encoded="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "${runtime_user}")"
migrator_user_encoded="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "${migrator_user}")"
env_mode="${GE_DB_ENV_MODE:-all}"

if [[ "${env_mode}" != "all" && "${env_mode}" != "migrator" && "${env_mode}" != "runtime" ]]; then
  echo "GE_DB_ENV_MODE must be all, migrator, or runtime" >&2
  exit 2
fi

printf 'export GE_CLOUD_SQL_PROXY_PORT=%q\n' "${proxy_port}"
if [[ "${env_mode}" == "all" || "${env_mode}" == "migrator" ]]; then
  printf 'export GE_DB_MIGRATOR_USER=%q\n' "${migrator_user}"
  printf 'export TARGET_DATABASE_URL=%q\n' "host=127.0.0.1 port=${proxy_port} dbname=ge user=${migrator_user}"
  printf 'export TARGET_API_DATABASE_URL=%q\n' "postgresql+asyncpg://${migrator_user_encoded}@127.0.0.1:${proxy_port}/ge"
fi
if [[ "${env_mode}" == "all" || "${env_mode}" == "runtime" ]]; then
  printf 'export GE_DB_RUNTIME_USER=%q\n' "${runtime_user}"
  printf 'export GE_API_DATABASE_URL=%q\n' "postgresql+asyncpg://${runtime_user_encoded}@127.0.0.1:${proxy_port}/ge"
fi
