#!/usr/bin/env bash

# Resolve destructive database operations through the repository-owned proxy.
# The local-test escape hatch is intentionally exact and exercised only by the
# disposable PostgreSQL integration test.
bind_ge_dev_target() {
  local operation="$1"
  GE_DB_LOCAL_TEST_TARGET_ACTIVE=false

  if [[ "${GE_DB_ALLOW_LOCAL_TEST_TARGET:-}" == "local-integration-test" ]]; then
    GE_DB_LOCAL_TEST_TARGET_ACTIVE=true
    require_env TARGET_DATABASE_URL
    require_env GE_DB_RUNTIME_USER
    require_env GE_DB_MIGRATOR_USER
    return
  fi

  local command_name
  for command_name in python3 ps terraform; do
    if ! command -v "${command_name}" >/dev/null 2>&1; then
      echo "required command is unavailable: ${command_name}" >&2
      exit 2
    fi
  done

  local terraform_root="${repo_root}/infra/control-plane/dev"
  local target_instance
  target_instance="$(terraform -chdir="${terraform_root}" output -raw instance_connection_name)"
  if [[ "${target_instance}" != *:ge-dev-pg ]]; then
    echo "refusing Terraform target '${target_instance}'; expected ge-dev-pg" >&2
    exit 2
  fi

  GE_DB_RUNTIME_USER="$(terraform -chdir="${terraform_root}" output -raw runtime_database_user)"
  GE_DB_MIGRATOR_USER="$(terraform -chdir="${terraform_root}" output -raw migrator_database_user)"
  local proxy_port="${GE_CLOUD_SQL_PROXY_PORT:-55432}"
  local proxy_identity_file="${GE_DB_PROXY_IDENTITY_FILE:-${terraform_root}/.terraform/ge-cloud-sql-proxy.identity}"
  if [[ ! -r "${proxy_identity_file}" ]]; then
    echo "refusing ${operation}: start the repository Cloud SQL proxy first" >&2
    exit 2
  fi

  local proxy_pid proxy_instance proxy_identity_port proxy_command
  read -r proxy_pid proxy_instance proxy_identity_port <"${proxy_identity_file}"
  proxy_command="$(ps -p "${proxy_pid}" -o command= 2>/dev/null || true)"
  if [[ "${proxy_instance}" != "${target_instance}" || "${proxy_identity_port}" != "${proxy_port}" \
    || "${proxy_command}" != *cloud-sql-proxy* || "${proxy_command}" != *"${target_instance}"* ]]; then
    echo "refusing ${operation}: active proxy is not bound to Terraform target ${target_instance}" >&2
    exit 2
  fi

  local migrator_user_encoded
  migrator_user_encoded="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1], safe=""))' "${GE_DB_MIGRATOR_USER}")"
  TARGET_DATABASE_URL="host=127.0.0.1 port=${proxy_port} dbname=ge user=${GE_DB_MIGRATOR_USER}"
  TARGET_API_DATABASE_URL="postgresql+asyncpg://${migrator_user_encoded}@127.0.0.1:${proxy_port}/ge"
}
