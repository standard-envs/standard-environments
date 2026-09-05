#!/usr/bin/env bash

# Resolve destructive database operations through the repository-owned proxy.
# The local-test escape hatch is intentionally exact and exercised only by the
# disposable PostgreSQL integration test.
bind_ge_dev_target() {
  local operation="$1"
  GE_DB_LOCAL_TEST_TARGET_ACTIVE=false

  if [[ "${GE_DB_ALLOW_LOCAL_TEST_TARGET:-}" == "local-integration-test" ]]; then
    require_env GE_DB_LOCAL_TEST_CLUSTER_ROOT
    if [[ ! -d "${GE_DB_LOCAL_TEST_CLUSTER_ROOT}" || "${GE_DB_LOCAL_TEST_CLUSTER_ROOT}" != /* ]]; then
      echo "GE_DB_LOCAL_TEST_CLUSTER_ROOT must be an existing absolute directory" >&2
      exit 2
    fi
    local local_target
    if ! local_target="$(python3 - "${TARGET_DATABASE_URL:-}" "${GE_DB_LOCAL_TEST_CLUSTER_ROOT}" <<'PY'
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlunsplit

url, cluster_root = sys.argv[1:]
try:
    parsed = urlsplit(url)
except ValueError:
    raise SystemExit(1)
query = parse_qs(parsed.query)
socket_hosts = query.get("host", [])
is_loopback = parsed.hostname in {"127.0.0.1", "localhost", "::1"} and not socket_hosts
is_private_socket = (
    parsed.hostname is None
    and len(socket_hosts) == 1
    and Path(socket_hosts[0]).is_absolute()
    and Path(socket_hosts[0]).resolve().is_relative_to(Path(cluster_root).resolve())
)
if (
    parsed.scheme not in {"postgres", "postgresql"}
    or not (is_loopback or is_private_socket)
    or parsed.path != "/ge"
    or not parsed.username
):
    raise SystemExit(1)
api_url = urlunsplit(("postgresql+asyncpg", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
print(api_url)
PY
    )"; then
      echo "refusing local integration target: expected a loopback or private-socket URI for database ge" >&2
      exit 2
    fi
    local cluster_root target_data_directory
    cluster_root="$(cd "${GE_DB_LOCAL_TEST_CLUSTER_ROOT}" && pwd -P)"
    target_data_directory="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c 'SHOW data_directory')"
    target_data_directory="$(cd "${target_data_directory}" && pwd -P)"
    if [[ "${target_data_directory}/" != "${cluster_root}/"* ]]; then
      echo "refusing local integration target outside disposable cluster root" >&2
      exit 2
    fi
    GE_DB_LOCAL_TEST_TARGET_ACTIVE=true
    require_env GE_DB_RUNTIME_USER
    require_env GE_DB_MIGRATOR_USER
    TARGET_API_DATABASE_URL="${local_target}"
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

database_identity() {
  local database_url="$1"
  psql "${database_url}" -XAt -F $'\t' -v ON_ERROR_STOP=1 \
    -c "SELECT COALESCE(inet_server_addr()::text, 'local-socket'), inet_server_port(), current_database()"
}

assert_target_destructive_privileges() {
  local ownership_ready
  ownership_ready="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 <<'SQL'
SELECT
  pg_has_role(current_user, database_owner.oid, 'USAGE')
  AND pg_has_role(current_user, schema_owner.oid, 'USAGE')
FROM pg_database AS database
JOIN pg_roles AS database_owner ON database_owner.oid = database.datdba
JOIN pg_namespace AS namespace ON namespace.nspname = 'public'
JOIN pg_roles AS schema_owner ON schema_owner.oid = namespace.nspowner
WHERE database.datname = current_database();
SQL
)"
  if [[ "${ownership_ready}" != "t" ]]; then
    echo "refusing operation: target migrator must inherit ownership of database ge and schema public" >&2
    exit 2
  fi
}

fence_target_runtime() {
  psql "${TARGET_DATABASE_URL}" -X -v ON_ERROR_STOP=1 \
    -v runtime_user="${GE_DB_RUNTIME_USER}" >/dev/null <<'SQL'
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), current_user) \gexec
SELECT format('REVOKE CONNECT ON DATABASE %I FROM PUBLIC', current_database()) \gexec
SELECT format('REVOKE CONNECT ON DATABASE %I FROM %I', current_database(), :'runtime_user') \gexec
SELECT pg_terminate_backend(pid)
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid();
SQL
  local other_target_sessions
  other_target_sessions="$(psql "${TARGET_DATABASE_URL}" -XAt -v ON_ERROR_STOP=1 -c \
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND pid <> pg_backend_pid()")"
  if [[ "${other_target_sessions}" != "0" ]]; then
    echo "refusing operation: ${other_target_sessions} target session(s) remain" >&2
    exit 2
  fi
}
