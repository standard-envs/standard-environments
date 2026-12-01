#!/usr/bin/env bash
# Polls the release bucket's zero.json (written by Deploy) and swaps Zero between blue/green slots
# with an atomic nftables redirect on port 4848. A failed standby swap keeps the active slot untouched.
# Usage: ge-zero-release.sh [--once | --ensure-slot-dirs <slot> | --redirect <slot>]
set -uo pipefail
umask 077
readonly config_dir="${GE_ZERO_CONFIG_DIR:-/etc/ge-zero}"
readonly data_dir="${GE_ZERO_DATA_DIR:-/var/lib/ge-zero}"
readonly md="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly storage="${GE_STORAGE_URL:-https://storage.googleapis.com}"
readonly poll="${GE_ZERO_RELEASE_POLL_SECONDS:-30}"
readonly nft_bin="${GE_NFT_BIN:-$(command -v nft 2>/dev/null || echo /usr/sbin/nft)}"

# Read one instance attribute from the GCE metadata service.
attribute() { curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/instance/attributes/$1"; }

# Publish rollout status as a guest attribute; log if the metadata write fails.
report() {
  echo "ge-zero-release: $1"
  curl -fsS --max-time 30 -X PUT -H 'Metadata-Flavor: Google' --data "$1" "$md/instance/guest-attributes/ge/zero-release" >/dev/null 2>&1 \
    || echo "ge-zero-release: could not write guest attribute ge/zero-release" >&2
}

# Run docker compose inside the Zero configuration directory.
compose() { docker compose --project-directory "$config_dir" "$@"; }

# Remove every image no container references; never fail a swap if prune errors.
prune_images() { docker image prune -af >/dev/null || echo "ge-zero-release: image prune failed" >&2; }

# Return the loopback listener port bound by the named slot.
slot_port() { [ "$1" = green ] && echo 24848 || echo 14848; }

# Read a single key's value from .env in config_dir.
read_env_var() { sed -n "s/^$1=//p" "$config_dir/.env" 2>/dev/null | head -n 1; }

# Create a slot data directory owned by container user 1000:1000 when running as root.
ensure_slot_dir() {
  mkdir -p "$1"
  chmod 0755 "$1"
  [ "$(id -u)" -eq 0 ] && chown 1000:1000 "$1" || true
}

# Print existing Litestream lineage directory basenames, one per line.
list_lineages() {
  local dir
  for dir in "$data_dir/litestream"/*; do
    [ -d "$dir" ] && basename "$dir"
  done
}

# Print newly added Litestream lineage directories relative to the pre-start snapshot.
list_new_lineages() {
  local before="$1" name
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    printf '%s\n' "$before" | grep -qxF -- "$name" || printf '%s\n' "$name"
  done < <(list_lineages)
}

# Prune superseded Litestream lineages only when standby's new lineage is unambiguously known.
prune_lineages() {
  local verified_new="$1" keep_active="" keep_retired="" dir base
  [ -n "$verified_new" ] || return 0
  keep_active="$(cat "$config_dir/active-lineage" 2>/dev/null || true)"
  keep_retired="$(cat "$config_dir/previous-lineage" 2>/dev/null || true)"
  [ -n "$keep_active" ] || return 0
  for dir in "$data_dir/litestream"/*; do
    [ -e "$dir" ] || continue
    base="$(basename "$dir")"
    [ "$base" = "$keep_active" ] && continue
    [ "$base" = "$keep_retired" ] && continue
    rm -rf "$dir" 2>/dev/null || echo "ge-zero-release: litestream lineage prune failed for $base" >&2
  done
}

# Atomically swap the dedicated inet nat table redirecting TCP 4848 to the target slot port.
apply_redirect() {
  command -v "$nft_bin" >/dev/null 2>&1 || [ -x "$nft_bin" ] || {
    echo "ge-zero-release: nft binary missing: $nft_bin" >&2
    return 1
  }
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

# Run compose with explicit blue/green image variables so interpolation never fails.
compose_with_images() {
  local slot="$1" new_image="$2" other_image="$3"
  shift 3
  local blue_img="$other_image" green_img="$other_image"
  if [ "$slot" = blue ]; then blue_img="$new_image"; else green_img="$new_image"; fi
  GE_ZERO_BLUE_IMAGE="$blue_img" GE_ZERO_GREEN_IMAGE="$green_img" compose "$@"
}

# Wait for standby healthcheck; capture container logs before teardown on failure.
wait_healthy() {
  local slot="$1" image="$2" other_image="$3"
  compose_with_images "$slot" "$image" "$other_image" up --detach --wait "zero-$slot" && return 0
  echo "ge-zero-release: $image is not healthy; log of zero-$slot, which runs $(compose_with_images "$slot" "$image" "$other_image" ps --all --format '{{.Image}}' "zero-$slot"):" >&2
  compose_with_images "$slot" "$image" "$other_image" logs --no-color "zero-$slot" >&2
  return 1
}

# Stop, remove, and wipe working replica files for one slot container.
teardown_slot() {
  local slot="$1" image="$2" other_image="$3"
  compose_with_images "$slot" "$image" "$other_image" stop "zero-$slot" >/dev/null 2>&1 || true
  compose_with_images "$slot" "$image" "$other_image" rm -f "zero-$slot" >/dev/null 2>&1 || true
  rm -rf "$data_dir/$slot"
}

# Atomically persist .env, active-slot, and known Litestream lineage markers.
write_slot_state() {
  local new_slot="$1" new_image="$2" prev_image="$3" new_lineage="$4" prev_lineage="$5"
  local blue_img="$prev_image" green_img="$prev_image"
  if [ "$new_slot" = blue ]; then blue_img="$new_image"; else green_img="$new_image"; fi
  printf 'GE_ZERO_BLUE_IMAGE=%s\nGE_ZERO_GREEN_IMAGE=%s\n' "$blue_img" "$green_img" >"$config_dir/.env.new" \
    && mv "$config_dir/.env.new" "$config_dir/.env" \
    && printf '%s\n' "$new_slot" >"$config_dir/active-slot.new" \
    && mv "$config_dir/active-slot.new" "$config_dir/active-slot" \
    || { rm -f "$config_dir/.env.new" "$config_dir/active-slot.new"; return 1; }
  if [ -n "$new_lineage" ]; then
    printf '%s\n' "$prev_lineage" >"$config_dir/previous-lineage.new" \
      && mv "$config_dir/previous-lineage.new" "$config_dir/previous-lineage" \
      && printf '%s\n' "$new_lineage" >"$config_dir/active-lineage.new" \
      && mv "$config_dir/active-lineage.new" "$config_dir/active-lineage" \
      || { rm -f "$config_dir/previous-lineage.new" "$config_dir/active-lineage.new"; return 1; }
  fi
}

# Pull, warm, redirect traffic to standby, and commit slot state; sets verified_new_lineage.
swap_to_standby() {
  local active="$1" standby="$2" new_image="$3" current_image="$4"
  local keep_image="${current_image:-$new_image}" pre_lineages="" prev_lineage="" added=""
  verified_new_lineage=""
  compose_with_images "$standby" "$new_image" "$keep_image" pull "zero-$standby" \
    || docker image inspect "$new_image" >/dev/null 2>&1 || return 1
  if [ -n "$(compose_with_images "$standby" "$new_image" "$keep_image" ps --all --format '{{.Image}}' "zero-$standby" 2>/dev/null)" ]; then
    teardown_slot "$standby" "$new_image" "$keep_image"
  fi
  rm -rf "$data_dir/$standby"
  ensure_slot_dir "$data_dir/litestream"
  ensure_slot_dir "$data_dir/$standby"
  pre_lineages="$(list_lineages)"
  prev_lineage="$(cat "$config_dir/active-lineage" 2>/dev/null || true)"
  # Twice: on 2026-12-01 one exit, which Docker restarted, rolled back a good image.
  if ! wait_healthy "$standby" "$new_image" "$keep_image" && ! wait_healthy "$standby" "$new_image" "$keep_image"; then
    teardown_slot "$standby" "$new_image" "$keep_image"
    return 1
  fi
  if ! apply_redirect "$(slot_port "$standby")"; then
    teardown_slot "$standby" "$new_image" "$keep_image"
    return 1
  fi
  added="$(list_new_lineages "$pre_lineages")"
  if [ -n "$added" ] && [ "$(printf '%s\n' "$added" | grep -c .)" -eq 1 ]; then
    verified_new_lineage="$added"
  fi
  if ! write_slot_state "$standby" "$new_image" "$keep_image" "$verified_new_lineage" "$prev_lineage"; then
    if [ "$active" = legacy ]; then
      "$nft_bin" delete table inet ge_zero_redirect >/dev/null 2>&1 || true
    else
      apply_redirect "$(slot_port "$active")" >/dev/null 2>&1 || true
    fi
    teardown_slot "$standby" "$new_image" "$keep_image"
    verified_new_lineage=""
    return 1
  fi
}

# Stop and delete the retired container and its slot working directory.
retire_active_slot() {
  local active="$1" active_image="$2" new_image="$3"
  if [ "$active" = legacy ]; then
    docker stop ge-zero-zero-1 >/dev/null 2>&1 || true
    docker rm -f ge-zero-zero-1 >/dev/null 2>&1 || true
    rm -rf "$data_dir/replica.db" "$data_dir/replica.db-"* "$data_dir/published.fingerprint"
  else
    teardown_slot "$active" "${active_image:-$new_image}" "$new_image"
  fi
}

# Apply zero.json once; returns 0 whatever happens so the poller keeps polling.
apply_once() {
  local bucket registry project token body image attempt release running active_slot current standby parsed commit
  local verified_new_lineage=""
  [ -s "$config_dir/zero.env" ] || return 0
  bucket="$(attribute ge-zero-release-bucket)" || return 0
  registry="$(attribute ge-zero-registry)" || return 0
  project="$(curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/project/project-id")" || return 0
  token="$(curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/instance/service-accounts/default/token" | jq -er .access_token)" || return 0
  body="$(curl -fsS --max-time 30 -H "Authorization: Bearer $token" "$storage/storage/v1/b/$bucket/o/zero.json?alt=media")" || return 0
  parsed="$(jq -er --arg p "$registry/$project/ge/zero@sha256:" '
    (.image | select(type == "string" and startswith($p) and (.[($p | length):] | test("\\A[0-9a-f]{64}\\z")))) as $img |
    ($img + "|" + ((.attempt | select(type == "string" and test("\\A[0-9A-Za-z.-]{1,64}\\z"))) // "") + "|"
      + ((.commit | select(type == "string" and test("\\A[0-9a-f]{40}\\z"))) // ""))
  ' <<<"$body")" || { report "zero.json names no zero digest; keeping the running image"; return 0; }
  IFS='|' read -r image attempt commit <<<"$parsed"
  release="$image $commit $attempt"
  running="running $image${attempt:+ attempt $attempt}"

  active_slot="$(cat "$config_dir/active-slot" 2>/dev/null || true)"
  case "$active_slot" in
    blue) current="$(read_env_var GE_ZERO_BLUE_IMAGE)"; standby="green" ;;
    green) current="$(read_env_var GE_ZERO_GREEN_IMAGE)"; standby="blue" ;;
    *) active_slot="legacy"; current="$(read_env_var GE_ZERO_IMAGE)"; standby="green" ;;
  esac

  if [ "$image" = "$current" ]; then
    [ "$(curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/instance/guest-attributes/ge/zero-release" 2>/dev/null)" = "$running" ] \
      || report "$running"
    return 0
  fi
  [ "$release" = "$(cat "$config_dir/failed-image" 2>/dev/null)" ] && return 0
  printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$registry" >/dev/null 2>&1 \
    || { report "registry login failed; keeping $current"; return 0; }

  prune_images
  if swap_to_standby "$active_slot" "$standby" "$image" "$current"; then
    # Redirect now points at the standby slot; report before draining the old slot and pruning.
    report "$running"
    retire_active_slot "$active_slot" "$current" "$image"
    prune_images
    prune_lineages "$verified_new_lineage"
  else
    printf '%s\n' "$release" >"$config_dir/failed-image"
    if [ -n "$current" ]; then
      report "could not start $image; keeping $current"
    else
      report "could not start $image; Zero may be down"
    fi
  fi
  return 0
}

case "${1:-}" in
  --ensure-slot-dirs) ensure_slot_dir "$data_dir/litestream"; ensure_slot_dir "$data_dir/${2:?slot required}"; exit 0 ;;
  --redirect) apply_redirect "$(slot_port "${2:?slot required}")"; exit $? ;;
  --once) apply_once; exit 0 ;;
esac
while :; do apply_once; sleep "$poll"; done
