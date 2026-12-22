#!/usr/bin/env bash
# Applies each new generation of gs://<GE_RELEASE_BUCKET>/release.json (KTD10) at start and on each write
# the bucket announces: validate, pull by digest, check health, publish the report. `--once` reads once.
set -euo pipefail

readonly MD="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
readonly STORAGE="${GE_STORAGE_URL:-https://storage.googleapis.com}"
readonly PUBSUB="${GE_PUBSUB_URL:-https://pubsub.googleapis.com}"
# Seconds before a pass that did not finish, or a failed pull, is tried again (the interval this agent once polled at).
readonly RETRY="${GE_RELEASE_RETRY_SECONDS:-30}"
readonly ROOT="${GE_ROOT:-/opt/ge}"
readonly HEALTH_TIMEOUT="${GE_HEALTH_TIMEOUT_SECONDS:-120}"
# The worker answers no HTTP; one that dies at startup shows up as restarts within this.
readonly SETTLE="${GE_RELEASE_SETTLE_SECONDS:-30}"
# /health/ready reaches Postgres and object storage; it answers 200 with "degraded" too.
readonly HEALTH_CHECKS="${GE_HEALTH_CHECKS:-api=http://127.0.0.1:8001/health/ready web=http://127.0.0.1:3000/health}"
# Services whose new container starts beside the old one on its port (SO_REUSEPORT), in order.
readonly SWAPS="${GE_SWAPS:-api=8001 web=3000}"
readonly APPLIED="${ROOT}/release.applied"
# The last healthy apply's generation beside the release.conf and compose.yaml it ran with;
# startup.sh removes it, so a boot applies the release again.
readonly HEALTHY="${ROOT}/release.healthy"
# The latest report, kept until Pub/Sub takes it; each pass sends it first and runs again while it is kept.
readonly OWED="${ROOT}/release.owed"
# set-release.sh takes this before it stops the agent, and each pass holds it, so a stop waits for an apply.
readonly LOCK="${GE_RELEASE_LOCK:-/run/ge-release.lock}"
# One-shot deadline for each request but a held pull, so none a pass makes under LOCK holds
# set-release.sh's stop without end; 30 s is the Zero agent's value (ge-zero-release.sh).
readonly REQUEST_SECONDS=30
# A held pull's deadline, meant to outlast the server's own hold (unmeasured); a pull it ends counts as an empty answer.
readonly PULL_SECONDS=120
# Written by startup.sh at boot: the deployer can write the release object and nothing
# else, so the registry, instance, endpoint and bucket come from here.
readonly CONF="${GE_RELEASE_CONF:-/etc/ge/release.conf}"

conf() { sed -n "s/^$1=//p" "${CONF}" 2>/dev/null || true; }

# Every curl the agent makes, ending at the one-shot deadline $1 (Code 11), so no request waits without end.
request() { local seconds="$1"; shift; curl --max-time "${seconds}" "$@"; }

# One instance metadata value; release_events.tf names the subscription and topic here.
metadata() { request "${REQUEST_SECONDS}" -fsS -H "Metadata-Flavor: Google" "${MD}/instance/attributes/$1"; }

# Write the VM account's token to a private header file, so it stays out of `ps`; prints the file.
auth_file() {
  local token file
  token="$(request "${REQUEST_SECONDS}" -fsS -H "Metadata-Flavor: Google" "${MD}/instance/service-accounts/default/token" \
    | jq -er .access_token)" || return 1
  file="$(mktemp)"
  printf 'Authorization: Bearer %s\n' "${token}" >"${file}"
  echo "${file}"
}

# Keep the outcome and publish it where set-release.sh waits (release_events.tf); the generation
# names the write it answers, so a fresh report is told from an old one with the same text.
report() {
  local message
  echo "ge-release: $1"
  message="$(jq -cn --arg data "$(printf '%s' "$1" | base64 -w0)" --arg generation "${generation}" \
    '{messages: [{data: $data, attributes: {vm: "main", generation: $generation}}]}')"
  # Kept beside any report an earlier failed send left, so each generation's waiter still gets its own.
  # A keep that fails (a full disk) leaves no later pass this report to resend, so it is sent once here.
  if printf '%s\n' "${message}" >>"${OWED}"; then
    publish_owed
  else
    echo "ge-release: could not keep the report in ${OWED}; sending it once" >&2
    publish "${message}" || true
  fi
}

# Send every kept report in one publish and drop them once Pub/Sub takes it; a refused send keeps them.
# A line a failed keep cut short is skipped, as its report was sent once when it was made.
# Review finding (PR 4210, over 1,000 kept reports exceed one publish's limit), shown invalid: a line is kept per
# release write during one publish outage, so 1,000 needs about six weeks of hourly writes, whose Deploys timed out
# long before; a batch size would be a cap with no incident behind it (CLAUDE.md Code 12).
publish_owed() {
  local body
  [[ -s "${OWED}" ]] || return 0
  body="$(jq -cRs '{messages: [split("\n")[] | fromjson? | .messages[]]}' "${OWED}")" || return 0
  if [[ "${body}" == '{"messages":[]}' ]] || publish "${body}"; then rm -f "${OWED}"; fi
}

# Publish one report body, a messages array; 1 when Pub/Sub did not take it.
publish() {
  local topic="" auth="" rc=1
  topic="$(metadata ge-release-report-topic)" && [[ -n "${topic}" ]] && auth="$(auth_file)" \
    && request "${REQUEST_SECONDS}" -fsS -X POST -H @"${auth}" -H "Content-Type: application/json" \
      --data-binary "$1" "${PUBSUB}/v1/${topic}:publish" >/dev/null && rc=0
  ((rc == 0)) || echo "ge-release: could not publish the report to ${topic:-ge-release-report-topic}" >&2
  [[ -z "${auth}" ]] || rm -f "${auth}"
  return "${rc}"
}

# Block on this VM's release subscription until release.json is written, and ack what came; 1 when a call failed.
wait_for_change() {
  local subscription="" auth body ids rc
  subscription="$(metadata ge-release-changes)" && [[ -n "${subscription}" ]] \
    || { echo "ge-release: metadata names no ge-release-changes subscription" >&2; return 1; }
  # The server holds each pull until a message arrives or its own bound passes, then this asks again (ADR-0011).
  # maxMessages is Pub/Sub's own ceiling for one pull, not a limit of ours.
  # Review note (local review, 2026-12-18), shown invalid: asking again at once after an empty answer
  # is the server-held wait batch_events.py makes in production (live-events.md), not a timer.
  while :; do
    auth="$(auth_file)" || return 1
    body="$(request "${PULL_SECONDS}" -fsS -X POST -H @"${auth}" -H "Content-Type: application/json" \
      --data '{"maxMessages":1000}' "${PUBSUB}/v1/${subscription}:pull")" || {
      rc=$?
      rm -f "${auth}"
      ((rc == 28)) && continue
      return 1
    }
    ids="$(jq -c '[.receivedMessages[]?.ackId]' <<<"${body}")" || { rm -f "${auth}"; return 1; }
    [[ "${ids}" == '[]' ]] || break
    rm -f "${auth}"
  done
  request "${REQUEST_SECONDS}" -fsS -X POST -H @"${auth}" -H "Content-Type: application/json" \
    --data "$(jq -cn --argjson ids "${ids}" '{ackIds: $ids}')" "${PUBSUB}/v1/${subscription}:acknowledge" >/dev/null \
    || echo "ge-release: could not ack ${subscription}; the wake comes again" >&2
  rm -f "${auth}"
}

# Record a healthy apply, the generation last, so a record cut short has none and a restart applies again.
remember_healthy() {
  rm -f "${HEALTHY}/generation"
  mkdir -p "${HEALTHY}" && cp "${CONF}" "${HEALTHY}/release.conf" \
    && cp "${ROOT}/compose.yaml" "${HEALTHY}/compose.yaml" \
    && printf '%s\n' "${generation}" >"${HEALTHY}/generation" \
    || echo "ge-release: could not record the healthy generation; a restart applies it again" >&2
}

# The generation a restart resumes from: the last healthy one while release.conf and compose.yaml
# are unchanged, else 0, so the start pass applies release.json again.
resumed_generation() {
  local saved
  if saved="$(cat "${HEALTHY}/generation" 2>/dev/null)" && [[ "${saved}" =~ ^[0-9]+$ ]] \
    && cmp -s "${CONF}" "${HEALTHY}/release.conf" && cmp -s "${ROOT}/compose.yaml" "${HEALTHY}/compose.yaml"; then
    echo "${saved}"
  else
    echo 0
  fi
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

# The line each HTTP service logs only once its socket listens: uvicorn's running line (ge_api.serve logs it
# too), and Next's from its listening handler. A container that fails first exits, which ends its log stream.
ready_line() {
  case "$1" in
    api) echo "Uvicorn running on " ;;
    web) echo "Ready in " ;;
  esac
}

# Wait up to $3 seconds (one past a spent deadline, as timeout 0 never ends) for service $1's container $2
# to log its ready line. Its log stream ends if it exits first (moby monitor.go Reset).
logged() {
  local started rc=1 seconds=$(($3 > 0 ? $3 : 1)) dir pid
  started="$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$2")" || return 1
  # Through a fifo, as bash before 4.4 sets no $! for <(...); the follower's own pid stops it once grep has the line.
  dir="$(mktemp -d)" || return 1
  mkfifo "${dir}/logs" || { rm -rf "${dir}"; return 1; }
  timeout "${seconds}" docker logs --follow --since "${started#* }" "$2" >"${dir}/logs" 2>&1 &
  pid=$!
  grep -qF -- "$(ready_line "$1")" <"${dir}/logs" && rc=0
  kill "${pid}" 2>/dev/null || true
  wait "${pid}" 2>/dev/null || true
  rm -rf "${dir}"
  return "${rc}"
}

# Whether one of container $1's processes holds a listener on port $2, read once after its ready line:
# the old container shares the port, so only the pids show the listener is the new one's.
binds() {
  local pids listeners
  pids="$(docker top "$1" -o pid)" || return 1
  pids="$(grep -xE '[0-9]+' <<<"${pids// /}" | paste -sd'|')" || return 1
  listeners="$(ss -Hltnp "sport = :$2")" || return 1
  [[ "${listeners}" =~ pid=(${pids}), ]]
}

# Whether the health check at $1 answers ok to one read.
serves() { request 5 -fsS "$1" 2>/dev/null | grep -q '"status":"ok"'; }

# Whether every HTTP check serves and every service stays up through the settle window;
# otherwise 1 with failed_service set.
healthy_within() {
  local deadline=$((SECONDS + HEALTH_TIMEOUT)) check expected baseline settled crashed service ids id
  baseline="$(restarts)" || { failed_service=compose; return 1; }
  for check in ${HEALTH_CHECKS}; do
    service="${check%%=*}"
    ids="$(compose ps -q "${service}")" || { failed_service=compose; return 1; }
    [[ -n "${ids}" ]] || { failed_service="${service}"; return 1; }
    # A lone container is the only one on its port, so an answer is its own; a log that
    # rotated since cannot hide it. One that does not answer yet has its ready line ahead.
    [[ "${ids}" != *$'\n'* ]] && serves "${check#*=}" && continue
    for id in ${ids}; do
      logged "${service}" "${id}" $((deadline - SECONDS)) || { failed_service="${service}"; return 1; }
    done
    until serves "${check#*=}"; do
      if ((SECONDS >= deadline)); then
        failed_service="${service}"
        return 1
      fi
      # polling-allowed: retry <shell>.healthy_within failure-only wait after a failed read of a service that logged it serves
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

# Start the new container beside the running one and remove the old once the new serves the port.
# One that never says so (an old container not sharing its port) is left to the plain `up`.
swap() {
  local service="$1" port="$2" old new
  old="$(compose ps -q "${service}")" || return 0
  # Exactly one running: two mean an earlier swap was cut short, and the plain `up` settles it.
  [[ -n "${old}" && "${old}" != *$'\n'* ]] || return 0
  compose up -d --no-deps --no-recreate --scale "${service}=2" "${service}" || return 0
  new="$(compose ps -aq "${service}" | grep -vxF "${old}" || true)"
  # Next logs its line on binding, before its handlers load; requests in that moment wait on them, not fail.
  if [[ -z "${new}" || "${new}" == *$'\n'* ]] || ! logged "${service}" "${new}" "${HEALTH_TIMEOUT}" \
    || ! binds "${new}" "${port}"; then
    echo "ge-release: the new ${service} did not serve :${port}; recreating it instead" >&2
    [[ -z "${new}" ]] || docker rm -f ${new} >/dev/null || true
    return 0
  fi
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

# Apply release JSON $1, or `none`, which stops the stack: validate, pull, swap, start,
# check health and report.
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
    remember_healthy
    # Old digests are never run again here; a rollback pulls by digest.
    docker image prune -af >/dev/null || echo "ge-release: image prune failed" >&2
  else
    report "${commit} failed:${failed_service}"
  fi
}

# One read of the release object; ifGenerationNotMatch answers 304 while it is unchanged.
# Clears retry_pass only for an answer it finished with: a 200 it applied or reported failed, 304 or 404.
read_release() {
  local bucket="$1" status body headers auth answered
  auth="$(auth_file)" || { echo "ge-release: no access token from the metadata server" >&2; return 0; }
  body="$(mktemp)" headers="$(mktemp)"
  status="$(request "${REQUEST_SECONDS}" -sS -o "${body}" -D "${headers}" -w '%{http_code}' -H @"${auth}" \
    "${STORAGE}/storage/v1/b/${bucket}/o/release.json?alt=media&ifGenerationNotMatch=${generation}")" \
    || status=000
  case "${status}" in
    200)
      answered="$(awk 'tolower($1) == "x-goog-generation:" { print $2 }' "${headers}" | tr -d '\r')"
      if [[ -n "${answered}" ]]; then
        generation="${answered}"
        retry_pass=0
        apply "$(cat "${body}")"
      else
        echo "ge-release: gs://${bucket}/release.json came with no x-goog-generation; not applied" >&2
      fi
      ;;
    304 | 404) retry_pass=0 ;; # unchanged, or nothing released yet
    *) echo "ge-release: gs://${bucket}/release.json answered HTTP ${status}" >&2 ;;
  esac
  rm -f "${body}" "${headers}" "${auth}"
}

# One pass: resend the kept reports, read release.json and apply a new generation. It runs again unless
# the read finished and no report is kept.
pass() {
  local bucket
  retry_pass=1
  publish_owed
  bucket="$(conf GE_RELEASE_BUCKET)"
  if [[ -n "${bucket}" ]]; then
    read_release "${bucket}"
  else
    echo "ge-release: ${CONF} names no GE_RELEASE_BUCKET" >&2
  fi
  [[ ! -s "${OWED}" ]] || retry_pass=1
}

# One pass holding LOCK on fd 9, released before the agent waits; Python's flock where flock(1) is missing.
locked_pass() {
  exec 9>"${LOCK}"
  if command -v flock >/dev/null; then flock 9; else python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'; fi
  pass
  exec 9>&-
}

# The start pass applies a write newer than the last healthy apply; after it, each write wakes one pass,
# and a pass that did not finish runs again after the retry wait.
main() {
  generation="$(resumed_generation)"
  locked_pass
  [[ "${1:-}" == --once ]] && return 0
  while :; do
    if ((retry_pass)); then
      # polling-allowed: retry <shell>.main failure-only wait before a pass that did not finish runs again
      sleep "${RETRY}"
    elif ! wait_for_change; then
      # polling-allowed: retry <shell>.main failure-only wait before a pull that failed is asked again
      sleep "${RETRY}"
      continue
    fi
    locked_pass
  done
}

main "$@"
