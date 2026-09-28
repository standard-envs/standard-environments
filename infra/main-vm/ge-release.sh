#!/usr/bin/env bash
# Applies the release named by the instance's `ge-release` metadata (KTD10): each
# change is validated, pulled by digest, health-checked and reported as ge/release.
# `none` stops the stack. `--once` handles the current value and exits.
set -euo pipefail

readonly MD="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly ROOT="${GE_ROOT:-/opt/ge}"
readonly HEALTH_TIMEOUT="${GE_HEALTH_TIMEOUT_SECONDS:-120}"
readonly HEALTH_CHECKS="${GE_HEALTH_CHECKS:-api=http://127.0.0.1:8001/health web=http://127.0.0.1:3000/health}"
readonly APPLIED="${ROOT}/release.applied"

md() { curl -fsS -H "Metadata-Flavor: Google" "${MD}/$1"; }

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
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) check
  for check in ${HEALTH_CHECKS}; do
    until curl -fsS -o /dev/null --max-time 5 "${check#*=}"; do
      if ((SECONDS >= deadline)); then
        failed_service="${check%%=*}"
        return 1
      fi
      sleep 2
    done
  done
}

stop() {
  if [[ "$(cat "${APPLIED}" 2>/dev/null)" != none && -f "${ROOT}/deploy.env" ]]; then
    compose down || { report "none failed:down"; return 0; }
  fi
  echo none >"${APPLIED}"
  report "none stopped"
}

apply() {
  local release="$1" commit host project registry image ref sql temporal refs=()
  [[ "${release}" == none ]] && { stop; return 0; }
  commit="$(jq -er '.commit | select(type == "string" and test("^[0-9a-f]{7,40}$"))' \
    <<<"${release}" 2>/dev/null)" || { report "unknown refused:commit is not a git sha"; return 0; }
  host="$(md instance/attributes/ge-registry-host)" \
    && project="$(md project/project-id)" \
    && sql="$(md instance/attributes/ge-cloud-sql-instance)" \
    && temporal="$(md instance/attributes/ge-temporal-endpoint)" \
    || { report "${commit} failed:metadata"; return 0; }
  registry="${host}/${project}/ge"
  for image in control_plane web; do
    ref="$(jq -r --arg key "${image}" '.[$key] // "" | strings' <<<"${release}")"
    if ! [[ "${ref}" =~ ^"${registry}"/[a-z0-9-]+@sha256:[0-9a-f]{64}$ ]]; then
      report "${commit} refused:${image} is not a digest in ${registry}"
      return 0
    fi
    refs+=("${ref}")
  done

  install -d -m 0700 "${ROOT}"
  md instance/attributes/ge-compose >"${ROOT}/compose.yaml.new" \
    || { report "${commit} failed:metadata"; return 0; }
  mv "${ROOT}/compose.yaml.new" "${ROOT}/compose.yaml"
  # The previous release stays on disk for a rollback by hand.
  [[ -f "${ROOT}/deploy.env" ]] && cp -p "${ROOT}/deploy.env" "${ROOT}/deploy.env.previous"
  (
    umask 077
    printf '%s\n' "GE_RELEASE_COMMIT=${commit}" "GE_CONTROL_PLANE_IMAGE=${refs[0]}" \
      "GE_WEB_IMAGE=${refs[1]}" "GE_CLOUD_SQL_INSTANCE=${sql}" \
      "GE_TEMPORAL_ENDPOINT=${temporal}" >"${ROOT}/deploy.env.new"
  )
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
