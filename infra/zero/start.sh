#!/usr/bin/env bash
# Retryable service start: pulls and starts the active Zero slot and restores the nftables redirect.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  umask 077
fi
config_dir="${GE_ZERO_CONFIG_DIR:-/etc/ge-zero}"
data_dir="${GE_ZERO_DATA_DIR:-/var/lib/ge-zero}"
release_bin="${GE_ZERO_RELEASE_BIN:-/usr/local/bin/ge-zero-release}"
lock_file="${GE_ZERO_LOCK_FILE:-$([ "$config_dir" = /etc/ge-zero ] && echo /run/ge-zero-swap.lock || echo "${config_dir%/*}/ge-zero-swap.lock")}"
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  readonly config_dir data_dir release_bin lock_file
fi

# Read one instance attribute without logging secret-bearing responses.
metadata() {
  curl -fsS -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"
}

# Pull the secret, start the active slot, and restore the redirect.
main() {
project="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/project/project-id)"
token="$(curl -fsS -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token | jq -er .access_token)"
secret="$(metadata ge-zero-env-secret)"
trap 'rm -f "$config_dir/zero.env.new.$$" "$config_dir/.env.new.$$" "$config_dir/active-slot.new.$$"' EXIT
curl -fsS -H "Authorization: Bearer $token" "https://secretmanager.googleapis.com/v1/projects/$project/secrets/$secret/versions/latest:access" \
  | jq -ej '.payload.data | strings | try @base64d catch error("invalid base64 in Zero environment")' >"$config_dir/zero.env.new.$$"
test -s "$config_dir/zero.env.new.$$"
chmod 0600 "$config_dir/zero.env.new.$$"
mv "$config_dir/zero.env.new.$$" "$config_dir/zero.env"
printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$(metadata ge-zero-registry)"

exec 9>"$lock_file"
"$release_bin" --lock-fd 9<&9
export GE_ZERO_LOCK_HELD=1

slot="$(cat "$config_dir/active-slot" 2>/dev/null || true)"
legacy=""
case "$slot" in
  blue|green)
    slot_image="$(sed -n "s/^GE_ZERO_$(printf '%s' "$slot" | tr '[:lower:]' '[:upper:]')_IMAGE=//p" "$config_dir/.env" 2>/dev/null | head -n 1)"
    blue_img="$(sed -n 's/^GE_ZERO_BLUE_IMAGE=//p' "$config_dir/.env" 2>/dev/null | head -n 1)"
    green_img="$(sed -n 's/^GE_ZERO_GREEN_IMAGE=//p' "$config_dir/.env" 2>/dev/null | head -n 1)"
    ;;
  *)
    legacy="$(sed -n 's/^GE_ZERO_IMAGE=//p' "$config_dir/.env" 2>/dev/null | head -n 1)"
    [ -n "$legacy" ] || legacy="$(sed -n 's/^GE_ZERO_BLUE_IMAGE=//p' "$config_dir/.env" 2>/dev/null | head -n 1)"
    slot="blue"
    slot_image="$legacy"
    blue_img="$legacy"
    green_img="$legacy"
    ;;
esac

"$release_bin" --ensure-slot-dirs "$slot"
other="$( [ "$slot" = green ] && echo blue || echo green )"
GE_ZERO_BLUE_IMAGE="$blue_img" GE_ZERO_GREEN_IMAGE="$green_img" \
  docker compose --project-directory "$config_dir" pull "zero-$slot" \
  || docker image inspect "$slot_image" >/dev/null 2>&1
held="$other"; [ -z "$legacy" ] || held=legacy
# The slot starting next takes the change log; one still running at unless-stopped would take it back (STA-477).
held_rc=0; "$release_bin" --hold-restart "$held" || held_rc=$?
# 2 means the held slot may still run at unless-stopped (probe or hold failed); systemd retries the start.
[ "$held_rc" -ne 2 ] || exit 1
if ! { GE_ZERO_BLUE_IMAGE="$blue_img" GE_ZERO_GREEN_IMAGE="$green_img" \
  docker compose --project-directory "$config_dir" up --detach "zero-$slot" && "$release_bin" --wait-ready "$slot"; }; then
  # A failed readiness wait can leave the slot running; restarting the held slot beside it is STA-477 again.
  if [ "$held_rc" -eq 0 ] && GE_ZERO_BLUE_IMAGE="$blue_img" GE_ZERO_GREEN_IMAGE="$green_img" \
    docker compose --project-directory "$config_dir" stop "zero-$slot" >/dev/null 2>&1; then
    "$release_bin" --restore-restart "$held" || true
  fi
  exit 1
fi
# A reboot mid-swap can leave the active slot at restart=no; the /run stale marker does not survive it.
"$release_bin" --restore-restart "$slot" || exit 1
"$release_bin" --redirect "$slot"

if [ -z "$(cat "$config_dir/active-slot" 2>/dev/null || true)" ]; then
  if ! "$release_bin" --retire-legacy; then
    # 0 means ge-zero-zero-1 is running or restarting; 2 (Docker cannot say) keeps blue serving.
    legacy_rc=0; "$release_bin" --slot-up legacy >/dev/null || legacy_rc=$?
    if [ "$legacy_rc" -eq 0 ]; then
      # Legacy gets unless-stopped back only once the slot is stopped, as above, or both take the change log.
      "$release_bin" --clear-redirect \
        && GE_ZERO_BLUE_IMAGE="$blue_img" GE_ZERO_GREEN_IMAGE="$green_img" \
          docker compose --project-directory "$config_dir" stop "zero-$slot" >/dev/null 2>&1 \
        && { "$release_bin" --restore-restart legacy || true; }
    fi
    exit 1
  fi
  if [ -n "$legacy" ]; then
    printf 'GE_ZERO_BLUE_IMAGE=%s\nGE_ZERO_GREEN_IMAGE=%s\n' "$legacy" "$legacy" >"$config_dir/.env.new.$$"
    mv "$config_dir/.env.new.$$" "$config_dir/.env"
  fi
  printf '%s\n' "$slot" >"$config_dir/active-slot.new.$$"
  mv "$config_dir/active-slot.new.$$" "$config_dir/active-slot"
fi

GE_ZERO_BLUE_IMAGE="$blue_img" GE_ZERO_GREEN_IMAGE="$green_img" \
  docker compose --project-directory "$config_dir" stop "zero-$other"
}

# startup.sh:86-91 installs this file; ge-zero.service ExecStart is line 103.
# The body runs only when this file is executed. Sourcing defines metadata and main.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  main
fi
