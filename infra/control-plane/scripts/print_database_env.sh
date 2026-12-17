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

source "${repo_root}/infra/control-plane/scripts/database_target.sh"
bind_ge_dev_target environment
proxy_socket_dir="${GE_CLOUD_SQL_PROXY_SOCKET_ROOT}/${GE_CLOUD_SQL_PROXY_INSTANCE}"
runtime_api_url="$(python3 - "${GE_DB_RUNTIME_USER}" "${proxy_socket_dir}" <<'PY'
import sys
from urllib.parse import quote, urlencode

user, socket_dir = sys.argv[1:]
print(f"postgresql+asyncpg://{quote(user, safe='')}@/ge?{urlencode({'host': socket_dir})}")
PY
)"
env_mode="${GE_DB_ENV_MODE:-all}"

if [[ "${env_mode}" != "all" && "${env_mode}" != "migrator" && "${env_mode}" != "runtime" ]]; then
  echo "GE_DB_ENV_MODE must be all, migrator, or runtime" >&2
  exit 2
fi

# The caller evaluates this output in its own environment.
printf 'unset %s\n' "${libpq_destination_overrides[@]}"
printf 'export GE_CLOUD_SQL_PROXY_SOCKET_ROOT=%q\n' "${GE_CLOUD_SQL_PROXY_SOCKET_ROOT}"
if [[ "${env_mode}" == "all" || "${env_mode}" == "migrator" ]]; then
  printf 'export GE_DB_MIGRATOR_USER=%q\n' "${GE_DB_MIGRATOR_USER}"
  printf 'export TARGET_DATABASE_URL=%q\n' "${TARGET_DATABASE_URL}"
  printf 'export TARGET_API_DATABASE_URL=%q\n' "${TARGET_API_DATABASE_URL}"
fi
if [[ "${env_mode}" == "all" || "${env_mode}" == "runtime" ]]; then
  printf 'export GE_DB_RUNTIME_USER=%q\n' "${GE_DB_RUNTIME_USER}"
  printf 'export GE_API_DATABASE_URL=%q\n' "${runtime_api_url}"
fi
