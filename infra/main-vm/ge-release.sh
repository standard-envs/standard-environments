#!/usr/bin/env bash
# Applies each change to the `ge-release` metadata (KTD10): validate, pull by digest, check
# health, report ge/release. `none` stops the stack; `--once` handles one value and exits.
set -euo pipefail

readonly MD="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly ROOT="${GE_ROOT:-/opt/ge}"
readonly HEALTH_TIMEOUT="${GE_HEALTH_TIMEOUT_SECONDS:-120}"
# /health/ready reaches Postgres and object storage; it answers 200 with "degraded" too.
readonly HEALTH_CHECKS="${GE_HEALTH_CHECKS:-api=http://127.0.0.1:8001/health/ready web=http://127.0.0.1:3000/health}"
readonly APPLIED="${ROOT}/release.applied"
# Written by startup.sh at boot. The deployer can set any metadata key, so a release
# reads only `ge-release` from metadata and trusts nothing else it could rewrite.
readonly CONF="${GE_RELEASE_CONF:-/etc/ge/release.conf}"

conf() { sed -n "s/^$1=//p" "${CONF}" 2>/dev/null || true; }

put_attribute() {
  curl -fsS -X PUT -H "Metadata-Flavor: Google" --data "$2" \
    "${MD}/instance/guest-attributes/ge/$1" >/dev/null \
    || echo "ge-release: could not write guest attribute ge/$1" >&2
}

# ge/release-sum names the value a report answers, so set-release.sh can tell a
# fresh report from an old one with the same text.
report() {
  echo "ge-release: $1"
  put_attribute release "$1"
  put_attribute release-sum "$(printf '%s' "${release_value}" | cksum | cut -d' ' -f1)"
}

compose() { docker compose -f "${ROOT}/compose.yaml" --env-file "${ROOT}/deploy.env" "$@"; }

healthy_within() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) check expected running service
  for check in ${HEALTH_CHECKS}; do
    until curl -fsS --max-time 5 "${check#*=}" 2>/dev/null | grep -q '"status":"ok"'; do
      if ((SECONDS >= deadline)); then
        failed_service="${check%%=*}"
        return 1
      fi
      sleep 2
    done
  done
  # The worker and the proxy answer no HTTP: every service must still be running.
  expected="$(compose config --services)" || { failed_service=compose; return 1; }
  running="$(compose ps --services --status running)" || { failed_service=compose; return 1; }
  for service in ${expected}; do
    grep -qx "${service}" <<<"${running}" || { failed_service="${service}"; return 1; }
  done
}

stop() {
  # Down even after a stop: a later release that failed at `up` can leave containers.
  if [[ -f "${ROOT}/deploy.env" ]]; then
    compose down || { report "none failed:down"; return 0; }
  fi
  echo none >"${APPLIED}"
  report "none stopped"
}

apply() {
  local release="$1" commit registry image ref sql temporal refs=()
  # `none:<time>` is set-release.sh's retry of a stop that failed.
  [[ "${release}" == none || "${release}" == none:* ]] && { stop; return 0; }
  commit="$(jq -er '.commit | select(type == "string" and test("^[0-9a-f]{7,40}$"))' \
    <<<"${release}" 2>/dev/null)" || { report "unknown refused:commit is not a git sha"; return 0; }
  registry="$(conf GE_REGISTRY)"
  sql="$(conf GE_CLOUD_SQL_INSTANCE)"
  temporal="$(conf GE_TEMPORAL_ENDPOINT)"
  if [[ -z "${registry}" || -z "${sql}" || -z "${temporal}" || ! -f "${ROOT}/compose.yaml" ]]; then
    report "${commit} failed:config"
    return 0
  fi
  for image in control_plane web; do
    ref="$(jq -r --arg key "${image}" '.[$key] // "" | strings' <<<"${release}")"
    if ! [[ "${ref}" =~ ^"${registry}"/[a-z0-9-]+@sha256:[0-9a-f]{64}$ ]]; then
      report "${commit} refused:${image} is not a digest in ${registry}"
      return 0
    fi
    refs+=("${ref}")
  done

  (
    umask 077
    printf '%s\n' "GE_RELEASE_COMMIT=${commit}" "GE_CONTROL_PLANE_IMAGE=${refs[0]}" \
      "GE_WEB_IMAGE=${refs[1]}" "GE_CLOUD_SQL_INSTANCE=${sql}" \
      "GE_TEMPORAL_ENDPOINT=${temporal}" >"${ROOT}/deploy.env.new"
  )
  # The previous release stays on disk for a rollback by hand; only a retry of the
  # identical release (same commit and digests) keeps the older one there.
  if [[ -f "${ROOT}/deploy.env" ]] && ! cmp -s "${ROOT}/deploy.env" "${ROOT}/deploy.env.new"; then
    cp -p "${ROOT}/deploy.env" "${ROOT}/deploy.env.previous"
  fi
  mv "${ROOT}/deploy.env.new" "${ROOT}/deploy.env"

  compose pull || { report "${commit} failed:pull"; return 0; }
  compose up -d --remove-orphans || { report "${commit} failed:up"; return 0; }
  printf '%s\n' "${release}" >"${APPLIED}"
  local failed_service=""
  if healthy_within; then
    report "${commit} healthy"
  else
    report "${commit} failed:${failed_service}"
  fi
}

main() {
  local etag=0 value new_etag
  headers="$(mktemp)"
  trap 'rm -f "${headers}"' EXIT
  while :; do
    if value="$(curl -fsS -D "${headers}" -H "Metadata-Flavor: Google" \
      "${MD}/instance/attributes/ge-release?wait_for_change=true&timeout_sec=300&last_etag=${etag}")"; then
      new_etag="$(awk 'tolower($1) == "etag:" { print $2 }' "${headers}" | tr -d '\r')"
      if [[ "${new_etag}" != "${etag}" ]]; then
        etag="${new_etag}"
        release_value="${value}"
        apply "${value}"
      fi
    elif [[ "${1:-}" != --once ]]; then
      # An unset key answers 404 at once instead of waiting.
      sleep 10
    fi
    [[ "${1:-}" == --once ]] && return 0
  done
}

main "$@"
