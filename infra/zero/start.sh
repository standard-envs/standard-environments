#!/usr/bin/env bash
# Retryable service start: a newly created environment secret may not have a version yet.
set -euo pipefail
umask 077
readonly config_dir="${GE_ZERO_CONFIG_DIR:-/etc/ge-zero}"

# Read one instance attribute without logging secret-bearing responses.
metadata() {
  curl -fsS -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

project="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
token="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token | jq -er .access_token)"
secret="$(metadata ge-zero-env-secret)"
trap 'rm -f "$config_dir/zero.env.new"' EXIT
curl -fsS -H "Authorization: Bearer $token" "https://secretmanager.googleapis.com/v1/projects/$project/secrets/$secret/versions/latest:access" \
  | jq -er .payload.data | base64 --decode >"$config_dir/zero.env.new"
test -s "$config_dir/zero.env.new"
chmod 0600 "$config_dir/zero.env.new"
mv "$config_dir/zero.env.new" "$config_dir/zero.env"
printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$(metadata ge-zero-registry)"
docker compose --project-directory "$config_dir" pull
docker compose --project-directory "$config_dir" up --detach --wait
