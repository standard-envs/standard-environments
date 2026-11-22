#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd -P)"
terraform_root="${repo_root}/infra/control-plane/dev"
target_file="${GE_DB_TARGET_IDENTITY_FILE:-${terraform_root}/.terraform/ge-cloud-sql-target.env}"

for command_name in install terraform; do
  if ! command -v "${command_name}" >/dev/null 2>&1; then
    echo "required command is unavailable: ${command_name}" >&2
    exit 2
  fi
done

# Review (pre-push), shown invalid: `terraform output` only reads state and starts no provider
# plugin, so a long TMPDIR cannot hit macOS's 104-byte socket limit here (probed 2026-11-21
# at 103 characters, where `terraform plan` failed). No socket folder is needed.
instance_connection_name="$(terraform -chdir="${terraform_root}" output -raw instance_connection_name)"
if [[ "${instance_connection_name}" != *:ge-dev-pg ]]; then
  echo "refusing Terraform target '${instance_connection_name}'; expected ge-dev-pg" >&2
  exit 2
fi

install -d -m 700 "$(dirname "${target_file}")"
umask 077
{
  printf 'GE_CLOUD_SQL_INSTANCE_CONNECTION_NAME=%q\n' "${instance_connection_name}"
  printf 'GE_DB_RUNTIME_USER=%q\n' "$(terraform -chdir="${terraform_root}" output -raw runtime_database_user)"
  printf 'GE_DB_MIGRATOR_USER=%q\n' "$(terraform -chdir="${terraform_root}" output -raw migrator_database_user)"
  printf 'GE_DB_RUNTIME_SERVICE_ACCOUNT=%q\n' "$(terraform -chdir="${terraform_root}" output -raw runtime_service_account)"
  printf 'GE_DB_MIGRATOR_SERVICE_ACCOUNT=%q\n' "$(terraform -chdir="${terraform_root}" output -raw migrator_service_account)"
} >"${target_file}"
chmod 600 "${target_file}"
echo "prepared protected Cloud SQL target identity at ${target_file}"
