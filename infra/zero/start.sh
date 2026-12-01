#!/usr/bin/env bash
# Retryable service start: pulls and starts the active Zero slot and restores the nftables redirect.
set -euo pipefail
umask 077
readonly config_dir="${GE_ZERO_CONFIG_DIR:-/etc/ge-zero}"
readonly data_dir="${GE_ZERO_DATA_DIR:-/var/lib/ge-zero}"
readonly nft_bin="${GE_NFT_BIN:-$(command -v nft 2>/dev/null || echo /usr/sbin/nft)}"

# Read one instance attribute without logging secret-bearing responses.
metadata() {
  curl -fsS -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

slot_port() { [ "$1" = green ] && echo 24848 || echo 14848; }

ensure_slot_dir() {
  mkdir -p "$1"
  chmod 0755 "$1"
  [ "$(id -u)" -eq 0 ] && chown 1000:1000 "$1" || true
}

apply_redirect() {
  "$nft_bin" -f - <<EOF
add table inet ge_zero_redirect
delete table inet ge_zero_redirect
table inet ge_zero_redirect {
  chain prerouting {
    type nat hook prerouting priority dstnat; policy accept;
    tcp dport 4848 redirect to :$1
  }
  chain output {
    type nat hook output priority -100; policy accept;
    tcp dport 4848 redirect to :$1
  }
}
EOF
}

project="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
token="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token | jq -er .access_token)"
secret="$(metadata ge-zero-env-secret)"
trap 'rm -f "$config_dir/zero.env.new" "$config_dir/.env.new" "$config_dir/active-slot.new"' EXIT
curl -fsS -H "Authorization: Bearer $token" "https://secretmanager.googleapis.com/v1/projects/$project/secrets/$secret/versions/latest:access" \
  | jq -er .payload.data | base64 --decode >"$config_dir/zero.env.new"
test -s "$config_dir/zero.env.new"
chmod 0600 "$config_dir/zero.env.new"
mv "$config_dir/zero.env.new" "$config_dir/zero.env"
printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$(metadata ge-zero-registry)"

slot="$(cat "$config_dir/active-slot" 2>/dev/null || true)"
case "$slot" in
  blue|green) ;;
  *)
    legacy="$(sed -n 's/^GE_ZERO_IMAGE=//p' "$config_dir/.env" 2>/dev/null | head -n 1)"
    slot="blue"
    if [ -n "$legacy" ]; then
      printf 'GE_ZERO_BLUE_IMAGE=%s\nGE_ZERO_GREEN_IMAGE=%s\n' "$legacy" "$legacy" >"$config_dir/.env.new"
      mv "$config_dir/.env.new" "$config_dir/.env"
    fi
    printf '%s\n' "$slot" >"$config_dir/active-slot.new"
    mv "$config_dir/active-slot.new" "$config_dir/active-slot"
    ;;
esac

ensure_slot_dir "$data_dir/litestream"
ensure_slot_dir "$data_dir/$slot"
other="$( [ "$slot" = green ] && echo blue || echo green )"
docker compose --project-directory "$config_dir" stop "zero-$other" >/dev/null 2>&1 || true
docker compose --project-directory "$config_dir" pull "zero-$slot" || docker image inspect "$(sed -n "s/^GE_ZERO_$(printf '%s' "$slot" | tr '[:lower:]' '[:upper:]')_IMAGE=//p" "$config_dir/.env" 2>/dev/null)" >/dev/null 2>&1
docker compose --project-directory "$config_dir" up --detach --wait "zero-$slot"
apply_redirect "$(slot_port "$slot")"
