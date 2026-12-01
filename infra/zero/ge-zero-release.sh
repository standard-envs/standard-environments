#!/usr/bin/env bash
# Polls the release bucket's zero.json (written by Deploy) and moves Zero to a new image.
# A failed swap keeps the running image; Deploy, waiting for "running <image> attempt <id>",
# holds the web.
# Usage: ge-zero-release.sh [--once]
set -uo pipefail
umask 077
readonly config_dir="${GE_ZERO_CONFIG_DIR:-/etc/ge-zero}"
readonly md="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly storage="${GE_STORAGE_URL:-https://storage.googleapis.com}"
readonly poll="${GE_ZERO_RELEASE_POLL_SECONDS:-30}"

# Read one instance attribute from the metadata service.
attribute() { curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/instance/attributes/$1"; }

# Publish what happened as a guest attribute, for whoever asks the VM; a failed write is logged.
report() {
  echo "ge-zero-release: $1"
  curl -fsS --max-time 30 -X PUT -H 'Metadata-Flavor: Google' --data "$1" "$md/instance/guest-attributes/ge/zero-release" >/dev/null 2>&1 \
    || echo "ge-zero-release: could not write guest attribute ge/zero-release" >&2
}

# Run compose in the Zero service directory.
compose() { docker compose --project-directory "$config_dir" "$@"; }

# Remove every image no container uses, so the VM holds the running image and the one it swaps to.
# A failed removal is logged and never fails a swap.
prune_images() { docker image prune -af >/dev/null || echo "ge-zero-release: image prune failed" >&2; }

# Wait for an image's healthcheck; a failed wait logs the container, which the next swap deletes.
# The header names the container's own image: an up that errors early leaves the old one.
wait_healthy() {
  GE_ZERO_IMAGE="$1" compose up --detach --wait && return 0
  echo "ge-zero-release: $1 is not healthy; log of the container, which runs $(compose ps --all --format '{{.Image}}' zero):" >&2
  GE_ZERO_IMAGE="$1" compose logs --no-color zero >&2
  return 1
}

# Start an image and wait for its healthcheck, then name it in .env, so a poller killed
# mid-swap leaves .env on the running image and the next poll applies the release again.
start_image() {
  # A failed pull stops the swap unless the image is here, as a restore's is in a registry outage.
  GE_ZERO_IMAGE="$1" compose pull || docker image inspect "$1" >/dev/null 2>&1 || return
  # Twice: on 2026-12-01 one exit, which Docker restarted, rolled back a good image.
  # Review (PR 3123), shown invalid: Code rule 12 keeps that date here. A swap ending after Deploy's
  # 600 s is no new state: one wait could already (10m start period), and every forward release
  # runs the new Zero beside the old worker until the main VM moves.
  wait_healthy "$1" || wait_healthy "$1" || return
  printf 'GE_ZERO_IMAGE=%s\n' "$1" >"$config_dir/.env.new" && mv "$config_dir/.env.new" "$config_dir/.env"
}

# Apply zero.json once; returns 0 whatever happens so the poller keeps polling.
apply_once() {
  local bucket registry project token body image attempt release running current
  # start.sh writes zero.env from the secret; until it does, no image can start or fail.
  [ -s "$config_dir/zero.env" ] || return 0
  bucket="$(attribute ge-zero-release-bucket)" || return 0
  registry="$(attribute ge-zero-registry)" || return 0
  project="$(curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/project/project-id")" || return 0
  token="$(curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/instance/service-accounts/default/token" | jq -er .access_token)" || return 0
  # No zero.json yet (no release has built one) is not an error.
  body="$(curl -fsS --max-time 30 -H "Authorization: Bearer $token" "$storage/storage/v1/b/$bucket/o/zero.json?alt=media")" || return 0
  # Only this project's ge/zero repository, then exactly a digest, so nothing else reaches .env.
  image="$(jq -er --arg p "$registry/$project/ge/zero@sha256:" '.image | select(type == "string"
    and startswith($p) and (.[($p | length):] | test("\\A[0-9a-f]{64}\\z")))' <<<"$body")" \
    || { report "zero.json names no zero digest; keeping the running image"; return 0; }
  attempt="$(jq -r '.attempt | select(type == "string" and test("\\A[0-9A-Za-z.-]{1,64}\\z")) // ""' <<<"$body")"
  # The release that named it: a newer release, or a new attempt at it, retries a failed digest.
  release="$image $(jq -r '.commit | select(type == "string" and test("\\A[0-9a-f]{40}\\z")) // ""' <<<"$body") $attempt"
  # Deploy waits for this attempt's own report, so an earlier "running" never stands in for it.
  running="running $image${attempt:+ attempt $attempt}"
  current="$(sed -n 's/^GE_ZERO_IMAGE=//p' "$config_dir/.env" 2>/dev/null)"
  if [ "$image" = "$current" ]; then
    # Deploy waits on this report before the web; after a reboot, or a kept digest, say it again.
    # It vouches for the digest, not uptime: a stopped container on the release's own image
    # serves no older protocol than the web, and Zero being down holds no release (#1203).
    [ "$(curl -fsS --max-time 30 -H 'Metadata-Flavor: Google' "$md/instance/guest-attributes/ge/zero-release" 2>/dev/null)" = "$running" ] \
      || report "$running"
    return 0
  fi
  # A digest that would not start waits for the next release instead of bouncing Zero every poll.
  [ "$release" = "$(cat "$config_dir/failed-image" 2>/dev/null)" ] && return 0
  printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$registry" >/dev/null 2>&1 \
    || { report "registry login failed; keeping $current"; return 0; }
  # The running container holds its image, so a disk already full is freed before the pull needs room.
  # Left as is: start.sh racing this poll costs one re-pull (compose up pulls a missing image), no container
  # means Zero is already down, and a failed swap leaves one unused image that the next release's pre-pull
  # prune removes.
  prune_images
  if start_image "$image"; then
    report "$running"
    # Deploy has its report; the previous image has no use now that the new one is healthy.
    prune_images
  else
    printf '%s\n' "$release" >"$config_dir/failed-image"
    if [ -n "$current" ] && start_image "$current" >/dev/null; then
      report "could not start $image; restored $current"
    else
      report "could not start $image and could not restore ${current:-any image}; Zero may be down"
    fi
  fi
  return 0
}

if [ "${1:-}" = "--once" ]; then apply_once; exit 0; fi
while :; do apply_once; sleep "$poll"; done
