#!/usr/bin/env bash
# Applies each new generation of gs://<GE_RELEASE_BUCKET>/release.json (KTD10): validate,
# pull by digest, check health, report ge/release. `none` stops the stack; `--once` polls once.
set -euo pipefail

readonly MD="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly STORAGE="${GE_STORAGE_URL:-https://storage.googleapis.com}"
readonly POLL="${GE_RELEASE_POLL_SECONDS:-30}"
readonly ROOT="${GE_ROOT:-/opt/ge}"
readonly HEALTH_TIMEOUT="${GE_HEALTH_TIMEOUT_SECONDS:-120}"
# The worker answers no HTTP; one that dies at startup shows up as restarts within this.
readonly SETTLE="${GE_RELEASE_SETTLE_SECONDS:-30}"
# /health/ready reaches Postgres and object storage; it answers 200 with "degraded" too.
readonly HEALTH_CHECKS="${GE_HEALTH_CHECKS:-api=http://127.0.0.1:8001/health/ready web=http://127.0.0.1:3000/health}"
# Services whose new container starts beside the old one on its port (SO_REUSEPORT), in order.
readonly SWAPS="${GE_SWAPS:-api=8001 web=3000}"
readonly APPLIED="${ROOT}/release.applied"
# Written by startup.sh at boot: the deployer can write the release object and nothing
# else, so the registry, instance, endpoint and bucket come from here.
readonly CONF="${GE_RELEASE_CONF:-/etc/ge/release.conf}"

conf() { sed -n "s/^$1=//p" "${CONF}" 2>/dev/null || true; }

put_attribute() {
  curl -fsS -X PUT -H "Metadata-Flavor: Google" --data "$2" \
    "${MD}/instance/guest-attributes/ge/$1" >/dev/null \
    || echo "ge-release: could not write guest attribute ge/$1" >&2
}

# ge/release-generation names the object generation a report answers, so set-release.sh
# can tell a fresh report from an old one with the same text.
report() {
  echo "ge-release: $1"
  put_attribute release "$1"
  put_attribute release-generation "${generation}"
}

# The lines that name a release; deploy.env's other lines are config from release.conf.
released() { sed -nE 's/^GE_(RELEASE_COMMIT|CONTROL_PLANE_IMAGE|WEB_IMAGE)=//p' "$1"; }
compose() { docker compose -f "${ROOT}/compose.yaml" --env-file "${ROOT}/deploy.env" "$@"; }

# `/<container> <restart count> <state>` per service, to compare across the settle window.
restarts() {
  local id ids
  ids="$(compose ps -q)" || return 1
  for id in ${ids}; do
    docker inspect -f '{{.Name}} {{.RestartCount}} {{.State.Status}}' "${id}" || return 1
  done
}

# Both sides of the settle window must include every configured service.
all_running() {
  local running service
  running="$(compose ps --services --status running)" || { failed_service=compose; return 1; }
  for service in ${expected}; do
    grep -qx "${service}" <<<"${running}" || { failed_service="${service}"; return 1; }
  done
}

healthy_within() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) check expected baseline settled crashed
  baseline="$(restarts)" || { failed_service=compose; return 1; }
  for check in ${HEALTH_CHECKS}; do
    until curl -fsS --max-time 5 "${check#*=}" 2>/dev/null | grep -q '"status":"ok"'; do
      if ((SECONDS >= deadline)); then
        failed_service="${check%%=*}"
        return 1
      fi
      sleep 2
    done
  done
  # Workers answer no HTTP. Check all configured services before and after settling.
  expected="$(compose config --services)" || { failed_service=compose; return 1; }
  all_running || return 1
  # compose restarts a crashed worker, so a snapshot can see it running between crashes.
  sleep "${SETTLE}"
  settled="$(restarts)" || { failed_service=compose; return 1; }
  all_running || return 1
  # Compare names, restart counts and states regardless of the order Docker returns.
  crashed="$(comm -3 <(sort <<<"${baseline}") <(sort <<<"${settled}") \
    | awk 'NR == 1 { sub("^/", "", $1); print $1 }')"
  if [[ -n "${crashed}" ]]; then
    failed_service="$(sed -E 's/^ge-(.*)-[0-9]+$/\1/' <<<"${crashed}")"
    return 1
  fi
}

# How many sockets listen on port $1 (two while an old and a new copy share it).
listeners() { ss -Hltn "sport = :$1" | wc -l; }

# Start the new container beside the running one and remove the old once the new listens.
# One that never listens (an old container not sharing its port) is left to the plain `up`.
swap() {
  local service="$1" port="$2" old before new deadline=$((SECONDS + HEALTH_TIMEOUT))
  old="$(compose ps -q "${service}")" || return 0
  # Exactly one running: two mean an earlier swap was cut short, and the plain `up` settles it.
  [[ -n "${old}" && "${old}" != *$'\n'* ]] || return 0
  before="$(listeners "${port}")" || return 0
  compose up -d --no-deps --no-recreate --scale "${service}=2" "${service}" || return 0
  # Next binds before its handlers load; requests in that moment wait on them, not fail.
  until (($(listeners "${port}") > before)); do
    if ((SECONDS >= deadline)); then
      new="$(compose ps -aq "${service}" | grep -vxF "${old}" || true)"
      echo "ge-release: the new ${service} did not listen on :${port}; recreating it instead" >&2
      [[ -z "${new}" ]] || docker rm -f ${new} >/dev/null || true
      return 0
    fi
    sleep 1
  done
  docker stop ${old} >/dev/null && docker rm ${old} >/dev/null \
    || echo "ge-release: could not remove the old ${service}" >&2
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
  local release="$1" commit registry image repository ref sql temporal sidecar refs=()
  local plugin_project plugin_account plugin_job plugin_region
  local sandbox_key sandbox_value
  local sandbox_keys=(
    GE_SANDBOX_PROJECT
    GE_SANDBOX_SUBNETWORK
    GE_SANDBOX_LAUNCHER_ACCOUNT
    GE_SANDBOX_GATEWAY_ACCOUNT
    GE_SANDBOX_OUTPUTS_BUCKET
    GE_SANDBOX_VAULT_BUCKET
    GE_SANDBOX_SSH_CA_KEY
    GE_SANDBOX_ENVIRONMENT
    GE_SANDBOX_GATEWAY_DOMAIN
    GE_SANDBOX_GATEWAY_AUDIENCE
    GE_SANDBOX_GATEWAY_ADDRESS
    GE_SANDBOX_EVENTS_SUBSCRIPTION
    GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION
  )
  [[ "${release}" == none ]] && { stop; return 0; }
  commit="$(jq -er '.commit | select(type == "string" and test("^[0-9a-f]{7,40}$"))' \
    <<<"${release}" 2>/dev/null)" || { report "unknown refused:commit is not a git sha"; return 0; }
  registry="$(conf GE_REGISTRY)"
  sql="$(conf GE_CLOUD_SQL_INSTANCE)"
  temporal="$(conf GE_TEMPORAL_ENDPOINT)"
  # Optional: unset, the release still applies and plugin runs fail saying so.
  plugin_project="$(conf GE_PLUGIN_RUN_PROJECT)"
  plugin_account="$(conf GE_PLUGIN_RUN_SERVICE_ACCOUNT)"
  plugin_job="$(conf GE_PLUGIN_RUN_JOB)"
  plugin_region="$(conf GE_PLUGIN_RUN_REGION)"
  if [[ -z "${registry}" || -z "${sql}" || -z "${temporal}" || ! -f "${ROOT}/compose.yaml" ]]; then
    report "${commit} failed:config"
    return 0
  fi
  sidecar="$(jq -r '.sidecar // "" | strings' <<<"${release}")"
  if [[ -n "${sidecar}" && ! "${sidecar}" =~ ^"${registry}"/harbor-egress-sidecar@sha256:[0-9a-f]{64}$ ]]; then
    report "${commit} refused:sidecar is not a digest in ${registry}/harbor-egress-sidecar"
    return 0
  fi
  for image in control_plane web; do
    # Each key names its own repository, never another image in the same registry.
    repository="${registry}/${image//_/-}"
    ref="$(jq -r --arg key "${image}" '.[$key] // "" | strings' <<<"${release}")"
    if ! [[ "${ref}" =~ ^"${repository}"@sha256:[0-9a-f]{64}$ ]]; then
      report "${commit} refused:${image} is not a digest in ${repository}"
      return 0
    fi
    refs+=("${ref}")
  done

  (
    umask 077
    lines=(
      "GE_RELEASE_COMMIT=${commit}"
      "GE_CONTROL_PLANE_IMAGE=${refs[0]}"
      "GE_WEB_IMAGE=${refs[1]}"
      "GE_CLOUD_SQL_INSTANCE=${sql}"
      "GE_TEMPORAL_ENDPOINT=${temporal}"
      "GE_PLUGIN_RUN_PROJECT=${plugin_project}"
      "GE_PLUGIN_RUN_SERVICE_ACCOUNT=${plugin_account}"
      "GE_PLUGIN_RUN_JOB=${plugin_job}"
      "GE_PLUGIN_RUN_REGION=${plugin_region}"
    )
    [[ -z "${sidecar}" ]] || lines+=("GE_GCPBATCH__EGRESS_SIDECAR_IMAGE=${sidecar}")
    for sandbox_key in "${sandbox_keys[@]}"; do
      sandbox_value="$(conf "${sandbox_key}")"
      [[ -z "${sandbox_value}" ]] || lines+=("${sandbox_key}=${sandbox_value}")
    done
    printf '%s\n' "${lines[@]}" >"${ROOT}/deploy.env.new"
  )
  # Only the last successful up can supply the rollback file. A failed pull or up
  # leaves the candidate in deploy.env so a later stop can still remove partial starts.
  local started
  if [[ -f "${APPLIED}" && -f "${ROOT}/deploy.env" ]] \
    && started="$(jq -er '.commit, .control_plane, .web' "${APPLIED}" 2>/dev/null)" \
    && [[ "${started}" == "$(released "${ROOT}/deploy.env")" ]] \
    && [[ "${started}" != "$(released "${ROOT}/deploy.env.new")" ]]; then
    cp -p "${ROOT}/deploy.env" "${ROOT}/deploy.env.previous"
  fi
  mv "${ROOT}/deploy.env.new" "${ROOT}/deploy.env"

  compose pull || { report "${commit} failed:pull"; return 0; }
  local pair
  for pair in ${SWAPS}; do
    swap "${pair%%=*}" "${pair#*=}"
  done
  compose up -d --remove-orphans || { report "${commit} failed:up"; return 0; }
  printf '%s\n' "${release}" >"${APPLIED}"
  local failed_service=""
  if healthy_within; then
    # Publish once in the selected running API container within one shared HEALTH_TIMEOUT deadline.
    if [[ "${HEALTH_TIMEOUT}" =~ ^[1-9][0-9]*$ ]]; then
      local publish_deadline in_container
      publish_deadline=$(($(date +%s) + HEALTH_TIMEOUT))
      in_container='left=$(($1 - $(date +%s))); [ "$left" -gt 0 ] || exit 124; [ "$left" -le "$2" ] || left="$2"; exec timeout --foreground --signal=KILL "${left}s" python -m ge_api.services.harness_catalog'
      timeout --signal=KILL "${HEALTH_TIMEOUT}s" bash -euo pipefail -c '
        image="$1" deadline="$2" budget="$3" cmd="$4"
        targets="$(docker ps -q \
          --filter "status=running" \
          --filter "label=com.docker.compose.project=ge" \
          --filter "label=com.docker.compose.service=api" \
          --filter "label=com.docker.compose.oneoff=False" \
          --filter "ancestor=${image}")"
        if [[ -z "${targets}" || "$(printf "%s\n" "${targets}" | wc -l)" -ne 1 ]]; then
          echo "ge-release: no unique running api container for selected image; keeping last committed catalog" >&2
          exit 0
        fi
        exec docker exec "${targets}" sh -c "${cmd}" sh "${deadline}" "${budget}"
      ' bash "${refs[0]}" "${publish_deadline}" "${HEALTH_TIMEOUT}" "${in_container}" \
        || echo "ge-release: harness catalog update failed; keeping last committed catalog" >&2
    else
      echo "ge-release: skipping harness catalog update: HEALTH_TIMEOUT (${HEALTH_TIMEOUT}) must be a positive integer" >&2
    fi
    report "${commit} healthy"
    # Old digests are never run again here; a rollback pulls by digest.
    docker image prune -af >/dev/null || echo "ge-release: image prune failed" >&2
  else
    report "${commit} failed:${failed_service}"
  fi
}

# One read of the release object; ifGenerationNotMatch answers 304 while it is unchanged.
poll() {
  local bucket="$1" token status body headers auth answered
  token="$(curl -fsS -H "Metadata-Flavor: Google" \
    "${MD}/instance/service-accounts/default/token" | jq -er .access_token)" \
    || { echo "ge-release: no access token from the metadata server" >&2; return 0; }
  body="$(mktemp)" headers="$(mktemp)" auth="$(mktemp)"
  printf 'Authorization: Bearer %s\n' "${token}" >"${auth}"
  status="$(curl -sS -o "${body}" -D "${headers}" -w '%{http_code}' -H @"${auth}" \
    "${STORAGE}/storage/v1/b/${bucket}/o/release.json?alt=media&ifGenerationNotMatch=${generation}")" \
    || status=000
  case "${status}" in
    200)
      answered="$(awk 'tolower($1) == "x-goog-generation:" { print $2 }' "${headers}" | tr -d '\r')"
      if [[ -n "${answered}" ]]; then
        generation="${answered}"
        apply "$(cat "${body}")"
      else
        echo "ge-release: gs://${bucket}/release.json came with no x-goog-generation; not applied" >&2
      fi
      ;;
    304 | 404) ;; # unchanged, or nothing released yet
    *) echo "ge-release: gs://${bucket}/release.json answered HTTP ${status}" >&2 ;;
  esac
  rm -f "${body}" "${headers}" "${auth}"
}

main() {
  local bucket
  generation=0
  bucket="$(conf GE_RELEASE_BUCKET)"
  while :; do
    if [[ -n "${bucket}" ]]; then
      poll "${bucket}"
    else
      echo "ge-release: ${CONF} names no GE_RELEASE_BUCKET" >&2
    fi
    [[ "${1:-}" == --once ]] && return 0
    sleep "${POLL}"
  done
}

main "$@"
