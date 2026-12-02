#!/usr/bin/env bash
# Runs a command, again after a transient network failure its stderr names; any other failure ends it.
# Usage: retry_network.sh [--stream] <command> [args...]; --stream sends stdout live, not once at the end.
set -uo pipefail

# Stderr text of a transient network failure; the first three were seen on 2026-12-02 (STA-198).
signatures='network is unreachable|Temporary failure in name resolution|error connecting to|i/o timeout|TLS handshake timeout|connection reset by peer'
# Pauses before each retry: three blips on 2026-12-02 (Deploy 46799254696 twice, Build images 46801298160) each cleared on a rerun.
pauses=(2 4 8)
sep=$'\036'

stream=false
if [[ "${1:-}" == --stream ]]; then
  stream=true
  shift
fi
(($#)) || { echo "usage: retry_network.sh [--stream] <command> [args...]" >&2; exit 2; }

if "$stream"; then
  # With no scratch dir there is nowhere to read stderr back from: run the command once,
  # as it ran before the helper, so its own exit status stands.
  if ! work="$(mktemp -d)"; then
    echo "::warning title=Network retry::no scratch directory; $1 runs once, without retries" >&2
    exec "$@"
  fi
  trap 'rm -rf "$work"' EXIT
  exec 4>&1
fi

# One try, setting status, err and (buffered) out. A buffered try keeps both streams in
# variables, not on disk; a streamed one shows both live and keeps stderr in $work/err.
attempt() {
  local result
  if "$stream"; then
    "$@" 2>&1 >&4 | tee "$work/err" >&2
    status=${PIPESTATUS[0]}
    IFS= read -r -d '' err <"$work/err"
    return
  fi
  result="$({ err="$("$@" 2>&1 >&3)"; printf '%s%s%s%s' "$sep" "$err" "$sep" "$?"; } 3>&1)"
  status=${result##*"$sep"}
  result=${result%"$sep"*}
  err=${result##*"$sep"}
  out=${result%"$sep"*}
  [[ -z "$err" ]] || printf '%s\n' "$err" >&2
}

# Review note: the scan reads a try's whole stderr, so a real failure whose log printed one of
# the signatures earlier reruns up to three times (about 14 s) and ends with the same error.
try=0
while :; do
  attempt "$@"
  if ((status == 0)) || [[ ! $err =~ $signatures ]] || ((try == ${#pauses[@]})); then
    break
  fi
  echo "::warning title=Network retry::$1 failed on '${BASH_REMATCH[0]}'; try $((try + 2)) of $((${#pauses[@]} + 1)) in ${pauses[try]} s" >&2
  # polling-allowed: retry <shell> failure-only backoff of 2, 4 and 8 s, three retries
  sleep "${pauses[try]}"
  try=$((try + 1))
done
"$stream" || printf '%s' "$out"
exit "$status"
