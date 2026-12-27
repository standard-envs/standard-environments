#!/usr/bin/env bash
# Applies zero.json at start and on each write the release bucket announces, swapping blue/green slots on port 4848.
# Usage: ge-zero-release.sh [--once | --ensure-slot-dirs <slot> | --retire-legacy | --redirect <slot> | --lock-fd
#   | --hold-restart <slot> | --restore-restart <slot> | --slot-up <slot> | --wait-ready <slot>]
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -uo pipefail
  umask 077
fi
config_dir="${GE_ZERO_CONFIG_DIR:-/etc/ge-zero}"
data_dir="${GE_ZERO_DATA_DIR:-/var/lib/ge-zero}"
md="${GE_METADATA_URL:-http://metadata.google.internal/computeMetadata/v1}"
storage="${GE_STORAGE_URL:-https://storage.googleapis.com}"
pubsub="${GE_PUBSUB_URL:-https://pubsub.googleapis.com}"
# Seconds before a pass that did not finish, or a failed pull, is tried again (the interval the agent once polled at).
retry="${GE_ZERO_RELEASE_RETRY_SECONDS:-30}"
# One-shot deadline for a slot to start and listen (slot_ready): the start_period its healthcheck gave it.
ready_seconds="${GE_ZERO_READY_SECONDS:-600}"
# One-shot deadlines for each request, and for a held pull, meant to outlast the server's own hold (unmeasured).
request_seconds=30 pull_seconds=120
nft_bin="${GE_NFT_BIN:-$(command -v nft 2>/dev/null || echo /usr/sbin/nft)}"
lock_file="${GE_ZERO_LOCK_FILE:-$([ "$config_dir" = /etc/ge-zero ] && echo /run/ge-zero-swap.lock || echo "${config_dir%/*}/ge-zero-swap.lock")}"
stale_marker="$(dirname "$lock_file")/ge-zero-stale-standby"
stale_marker_checked=0
retry_pass=0
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  readonly config_dir data_dir md storage pubsub retry ready_seconds request_seconds pull_seconds nft_bin lock_file stale_marker
fi

# Acquire an exclusive advisory lock on open file descriptor 9.
acquire_lock() {
  if command -v flock >/dev/null 2>&1; then
    flock 9 9<&9
  else
    python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)' 9<&9
  fi
}

# Every curl the agent makes, ending at the one-shot deadline $1 (Code 11), so no request waits without end.
request() { local seconds="$1"; shift; curl --max-time "$seconds" "$@"; }

# Read one instance attribute from the GCE metadata service.
attribute() { request "$request_seconds" -fsS -H 'Metadata-Flavor: Google' "$md/instance/attributes/$1"; }

# Print this VM account's access token from the metadata server.
access_token() { request "$request_seconds" -fsS -H 'Metadata-Flavor: Google' "$md/instance/service-accounts/default/token" | jq -er .access_token; }

# The token as a header line for curl's -H @<(...), so it stays out of the process list.
bearer() { printf 'Authorization: Bearer %s\n' "$1"; }

# Publish rollout status where Deploy waits for it (release_events.tf); one that did not go out arms the retry pass,
# which reports a running image again but skips a failed digest silently, as Deploy waits only for `running`.
report() {
  local topic="" token message
  echo "ge-zero-release: $1"
  message="$(jq -cn --arg text "$1" '{messages: [{data: ($text | @base64), attributes: {vm: "zero"}}]}')"
  topic="$(attribute ge-release-report-topic)" && [ -n "$topic" ] && token="$(access_token)" \
    && request "$request_seconds" -fsS -X POST -H @<(bearer "$token") -H 'Content-Type: application/json' --data "$message" \
      "$pubsub/v1/$topic:publish" >/dev/null 2>&1 \
    || { echo "ge-zero-release: could not publish the report to ${topic:-ge-release-report-topic}" >&2; retry_pass=1; }
}

# Block on this VM's release subscription until zero.json is written, and ack what came; 1 when a call failed.
wait_for_change() {
  local subscription="" token body ids rc
  subscription="$(attribute ge-release-changes)" && [ -n "$subscription" ] \
    || { echo "ge-zero-release: metadata names no ge-release-changes subscription" >&2; return 1; }
  # The server holds each pull until a message arrives or its own bound passes, then this asks again (ADR-0011).
  # maxMessages is Pub/Sub's own ceiling for one pull, not a limit of ours.
  # Review note (local review, 2026-12-18), shown invalid: asking again at once after an empty answer
  # is the server-held wait batch_events.py makes in production (live-events.md), not a timer.
  while :; do
    token="$(access_token)" || return 1
    body="$(request "$pull_seconds" -fsS -X POST -H @<(bearer "$token") -H 'Content-Type: application/json' \
      --data '{"maxMessages":1000}' "$pubsub/v1/$subscription:pull")" || { rc=$?; [ "$rc" = 28 ] && continue; return 1; }
    ids="$(jq -c '[.receivedMessages[]?.ackId]' <<<"$body")" || return 1
    [ "$ids" = '[]' ] || break
  done
  request "$request_seconds" -fsS -X POST -H @<(bearer "$token") -H 'Content-Type: application/json' \
    --data "$(jq -cn --argjson ids "$ids" '{ackIds: $ids}')" "$pubsub/v1/$subscription:acknowledge" >/dev/null \
    || echo "ge-zero-release: could not ack $subscription; the wake comes again" >&2
}

# Run docker compose inside the Zero configuration directory.
compose() { docker compose --project-directory "$config_dir" "$@"; }

# Name the Docker container compose runs for a slot.
# Review (2026-12-05), shown invalid: compose names these from project ge-zero, the basename of the
# only production config_dir (/etc/ge-zero); start.sh and retire already name ge-zero-zero-1 this way.
slot_container() { [ "$1" = legacy ] && echo ge-zero-zero-1 || echo "ge-zero-zero-$1-1"; }

# Set a slot's restart policy; "no" keeps it down after its standby takes the change log (STA-477).
set_slot_restart() {
  local name; name="$(slot_container "$1")"
  docker update --restart="$2" "$name" >/dev/null 2>&1 || { echo "ge-zero-release: could not set restart=$2 on $name" >&2; return 1; }
}

# Give a held slot unless-stopped back and start it, since it may have exited while held.
restore_slot() {
  set_slot_restart "$1" unless-stopped || return 1
  docker start "$(slot_container "$1")" >/dev/null 2>&1 || { echo "ge-zero-release: could not start $(slot_container "$1")" >&2; return 1; }
}

# Print a slot's state (running or restarting, empty when down); returns 2 when Docker cannot say.
slot_state() {
  docker ps --filter "name=^/$(slot_container "$1")\$" --filter status=running --filter status=restarting --format '{{.State}}' \
    || { echo "ge-zero-release: could not tell whether $(slot_container "$1") is running" >&2; return 2; }
}

# Set a running or restarting slot to restart=no before another starts; 1 means it is down, 2 that it cannot be probed or held.
hold_running_slot() {
  local state=""
  state="$(slot_state "$1")" || return 2
  [ -n "$state" ] || return 1
  set_slot_restart "$1" no || return 2
  # docker update leaves a restart Docker already scheduled in place; only stop cancels it (STA-477).
  # Read again under restart=no, which schedules no new restart, so one begun before the update is seen.
  state="$(slot_state "$1")" || return 2
  [ "$state" != restarting ] || docker stop "$(slot_container "$1")" >/dev/null 2>&1 \
    || { echo "ge-zero-release: could not stop restarting $(slot_container "$1")" >&2; return 2; }
}

# Run one command line helper under the swap lock unless the caller already holds it.
with_swap_lock() {
  if [ "${GE_ZERO_LOCK_HELD:-0}" = 1 ]; then
    "$@"
  else
    ( acquire_lock && "$@" ) 9>"$lock_file"
  fi
}

# Remove every image no container references; never fail a swap if prune errors.
prune_images() { docker image prune -af >/dev/null || echo "ge-zero-release: image prune failed" >&2; }

# Return the loopback listener port bound by the named slot.
slot_port() { [ "$1" = green ] && echo 24848 || echo 14848; }

# Read a single key's value from .env in config_dir.
read_env_var() { sed -n "s/^$1=//p" "$config_dir/.env" 2>/dev/null | head -n 1; }

# Create a directory inside data_dir via dir-fd/O_NOFOLLOW so symlinks cannot hijack chmod/chown.
ensure_slot_dir() {
  # Tests set GE_ZERO_MOCK_SLOT_DIR to skip this python fork. Production leaves it unset.
  # The symlink case clears it and still runs the O_NOFOLLOW path.
  if [ "${GE_ZERO_MOCK_SLOT_DIR:-}" = 1 ]; then
    mkdir -p -- "$1"
    return 0
  fi
  python3 - "$data_dir" "$1" <<'PY'
import errno, os, sys

data_dir, target = os.path.normpath(sys.argv[1]), os.path.normpath(sys.argv[2])
rel = os.path.relpath(target, data_dir)
if rel == ".." or rel.startswith(".." + os.sep):
    sys.stderr.write(f"ge-zero-release: slot dir outside data_dir: {target}\n")
    sys.exit(1)

flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
parent = os.open(os.path.dirname(data_dir) or ".", os.O_RDONLY | os.O_DIRECTORY)
fd = None
try:
    base = os.path.basename(data_dir)
    try:
        os.mkdir(base, 0o755, dir_fd=parent)
    except FileExistsError:
        pass
    try:
        fd = os.open(base, flags, dir_fd=parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            sys.stderr.write(f"ge-zero-release: refusing symlink data_dir: {data_dir}\n")
            sys.exit(1)
        raise
finally:
    os.close(parent)

try:
    if rel != ".":
        for part in rel.split(os.sep):
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    sys.stderr.write(f"ge-zero-release: refusing symlink slot dir: {target}\n")
                    sys.exit(1)
                raise
            os.close(fd)
            fd = nxt
    os.fchmod(fd, 0o755)
    if os.geteuid() == 0:
        os.fchown(fd, 1000, 1000)
finally:
    if fd is not None:
        os.close(fd)
PY
}

# Print existing Litestream lineage directory basenames, one per line.
list_lineages() {
  local dir
  [ ! -L "$data_dir" ] && [ ! -L "$data_dir/litestream" ] || return 0
  for dir in "$data_dir/litestream"/*; do
    [ -d "$dir" ] && [ ! -L "$dir" ] && basename "$dir"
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

# Print the lineage messages in zero-<slot>'s compose log, one "<message> file:///data/litestream/<id>" a line.
slot_log_lineages() {
  compose_with_images "$1" "$2" "$3" logs --no-color "zero-$1" 2>&1 \
    | grep -oE '(setting up backup to|restoring replica from) file:///data/litestream/[A-Za-z0-9_-]+'
}

# Print the ids log text $1 gives after message $2, in log order.
lineages_after() { printf '%s\n' "$1" | sed -n "s#^$2 file:///data/litestream/##p"; }

# Print id $1 when it is one of the lineage folders.
existing_lineage() { [ -n "$1" ] && list_lineages | grep -xF -- "$1"; }

# Return success when a recorded lineage names a real folder rather than being lost.
lineage_known() { [ -n "$1" ] && [ "$1" != unknown ]; }

# Prune superseded Litestream lineages via dir-fd/O_NOFOLLOW only when active/previous are known.
prune_lineages() {
  # Retain active + previous lineages (max 2): 2026-11-16 20 GiB disk-fill incident (Deploy 43978726847)
  # and 2026-12-01 compressed backup sizing (~1-2.3 GiB/lineage on /var/lib/ge-zero).
  local verified_new="$1" keep_active="" keep_retired="" keep_lineages=2
  [ -n "$verified_new" ] || return 0
  keep_active="$(cat "$config_dir/active-lineage" 2>/dev/null || true)"
  keep_retired="$(cat "$config_dir/previous-lineage" 2>/dev/null || true)"
  lineage_known "$keep_active" && lineage_known "$keep_retired" || return 0
  python3 - "$data_dir" "$keep_active" "$keep_retired" "$keep_lineages" <<'PY'
import os, sys

data_dir, keep_active, keep_retired, keep_limit = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

def rmtree_at(parent_fd: int, name: str) -> None:
    """Recursively delete entry under parent_fd without following symlinks."""
    try:
        sub_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError:
        os.unlink(name, dir_fd=parent_fd)
        return
    try:
        for entry in list(os.scandir(sub_fd)):
            rmtree_at(sub_fd, entry.name)
    finally:
        os.close(sub_fd)
    os.rmdir(name, dir_fd=parent_fd)

try:
    dfd = os.open(data_dir, flags)
except OSError as exc:
    sys.stderr.write(f"ge-zero-release: skipping litestream prune on unsafe data_dir: {exc}\n")
    sys.exit(0)
try:
    lfd = os.open("litestream", flags, dir_fd=dfd)
except OSError as exc:
    os.close(dfd)
    sys.stderr.write(f"ge-zero-release: skipping litestream prune on unsafe litestream dir: {exc}\n")
    sys.exit(0)
os.close(dfd)
try:
    keep = {k for k in list(dict.fromkeys((keep_active, keep_retired)))[:keep_limit] if k}
    active = int(keep_active) if keep_active.isdecimal() else 0
    for entry in os.scandir(lfd):
        # Zero 1.12 names each copy Date.now() (initial-sync.js:55, replica-restore.js:18,
        # change-source-init.js:53): a later one may be in use, and a non-number is not Zero's.
        if entry.name in keep or not (entry.name.isdecimal() and int(entry.name) < active):
            continue
        try:
            rmtree_at(lfd, entry.name)
        except OSError:
            sys.stderr.write(f"ge-zero-release: litestream lineage prune failed for {entry.name}\n")
finally:
    os.close(lfd)
PY
}

# Print the slot port targeted by nftables; exit 1 if nft is missing or listing fails.
redirected_port() {
  local out="" rc=0
  command -v "$nft_bin" >/dev/null 2>&1 || [ -x "$nft_bin" ] || {
    echo "ge-zero-release: nft binary missing: $nft_bin" >&2
    return 1
  }
  out="$("$nft_bin" list table inet ge_zero_redirect 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    case "$out" in
      *"Error: No such file or directory"*) return 0 ;;
      *) echo "ge-zero-release: nft list failed: $out" >&2; return 1 ;;
    esac
  fi
  printf '%s\n' "$out" | sed -n 's/.*tcp dport 4848 redirect to :\([0-9][0-9]*\).*/\1/p' | head -n 1
}

# Restore nftables redirect back to active (or delete table for legacy) before standby teardown.
rollback_redirect() {
  if [ "$1" = legacy ]; then
    "$nft_bin" delete table inet ge_zero_redirect >/dev/null 2>&1
  else
    apply_redirect "$(slot_port "$1")" >/dev/null 2>&1
  fi
}

# Atomically swap the dedicated inet nat table redirecting TCP 4848 to the target slot port.
apply_redirect() {
  command -v "$nft_bin" >/dev/null 2>&1 || [ -x "$nft_bin" ] || {
    echo "ge-zero-release: nft binary missing: $nft_bin" >&2
    return 1
  }
  # Debian 12 nftables lacks `destroy table`; an idempotent `add table` before `delete` swaps the table atomically.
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
    fib daddr type local tcp dport 4848 redirect to :$1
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

# A new fifo in its own temp folder; a follower streams into it, as macOS bash 3.2 sets no $! for <(...).
new_fifo() {
  local dir parent
  parent="$(dirname "$lock_file")" || return 1
  dir="$(mktemp -d "$parent/ge-zero-release.XXXXXX")" || return 1
  mkfifo "$dir/stream" && echo "$dir/stream" || { rm -rf "$dir"; return 1; }
}

# Stop follower $1 and remove its fifo $2 with the fifo's folder.
stop_follower() {
  kill "$1" 2>/dev/null
  wait "$1" 2>/dev/null
  rm -rf "${2%/*}"
}

# Wait until a slot's zero-cache answers, else logs since its start that it listens and answers once more (its stream ends
# if the container exits, moby monitor.go Reset); a slot not running first waits for Docker's next start, in one ready_seconds.
slot_ready() {
  local name since started rc=1 end left fifo pid
  name="$(slot_container "$1")"
  # Review note (PR 4210, 2026-12-22), shown invalid: end is set before the start-event wait, so the log wait
  # below gets only what that wait left (the 600/100 harness test); the event wait is the first, so it has it all.
  since="$(python3 -c 'import time; print("%d.%09d" % divmod(time.time_ns(), 10**9))')" || return 1
  end=$(($(date +%s) + ready_seconds))
  if [ "$(docker inspect -f '{{.State.Status}}' "$name" 2>/dev/null)" != running ]; then
    fifo="$(new_fifo)" || return 1
    timeout "$ready_seconds" docker events --since "$since" --filter "container=$name" --filter event=start >"$fifo" &
    pid=$!
    read -r _ <"$fifo" || rc=2
    stop_follower "$pid" "$fifo"
    [ "$rc" -ne 2 ] || return 1
  fi
  # The slot's own port answers only once it listens, which its log, rotated since, may no longer say.
  # Review note (local review, 2026-12-19), shown invalid: the 5 s read is a one-shot deadline (CLAUDE.md
  # Code 11), not a cap; it bounds one read under the swap lock, as serves and REQUEST_SECONDS do in ge-release.sh.
  request 5 -fsS -o /dev/null "http://127.0.0.1:$(slot_port "$1")/keepalive" 2>/dev/null && return 0
  # What the start and that read left of the deadline, at least 1 s, since timeout 0 never ends.
  left=$((end - $(date +%s))); [ "$left" -gt 0 ] || left=1
  # Followed from the container's own start, so a line logged before that read still counts once a read answers.
  started="$(docker inspect -f '{{.State.StartedAt}}' "$name")" && fifo="$(new_fifo)" || return 1
  # Review note (PR 4210, 2026-12-21), shown invalid: the pinned @rocicorp/zero 1.12.0 logs this line,
  # `${this.id} listening at` (http-service.js:52) with id `zero-dispatcher` (zero-dispatcher.js:11).
  timeout "$left" docker logs --follow --since "$started" "$name" >"$fifo" 2>&1 &
  pid=$!
  grep -qF 'zero-dispatcher listening' <"$fifo" && rc=0
  stop_follower "$pid" "$fifo"
  # A line logged before or during that read may come from a listener that drained since (SelfDrain answers
  # /keepalive 503, http-service.js:44, run-worker.js:55), so it counts only if one more read answers.
  [ "$rc" -ne 0 ] || request 5 -fsS -o /dev/null "http://127.0.0.1:$(slot_port "$1")/keepalive" 2>/dev/null || rc=1
  return "$rc"
}

# Start a slot and wait until it listens; capture container logs before teardown on failure.
wait_healthy() {
  local slot="$1" image="$2" other_image="$3"
  compose_with_images "$slot" "$image" "$other_image" up --detach "zero-$slot" && slot_ready "$slot" && return 0
  echo "ge-zero-release: $image is not healthy; log of zero-$slot, which runs $(compose_with_images "$slot" "$image" "$other_image" ps --all --format '{{.Image}}' "zero-$slot"):" >&2
  compose_with_images "$slot" "$image" "$other_image" logs --no-color "zero-$slot" >&2
  return 1
}

# Stop, remove, and wipe working replica files only after confirming the container stopped.
# 2 means stopped, but its container or its working files are still there.
teardown_slot() {
  local slot="$1" image="$2" other_image="$3" stop_rc=0 rm_rc=0 running=""
  compose_with_images "$slot" "$image" "$other_image" stop "zero-$slot" >/dev/null 2>&1 || stop_rc=$?
  compose_with_images "$slot" "$image" "$other_image" rm -f "zero-$slot" >/dev/null 2>&1 || rm_rc=$?
  if ! running="$(compose_with_images "$slot" "$image" "$other_image" ps --status running --format '{{.Image}}' "zero-$slot" 2>/dev/null)" \
    || [ -n "$running" ] || { [ "$stop_rc" -ne 0 ] && [ "$rm_rc" -ne 0 ]; }; then
    echo "ge-zero-release: could not stop zero-$slot; keeping $data_dir/$slot" >&2
    return 1
  fi
  if ! rm -rf "$data_dir/$slot"; then
    echo "ge-zero-release: could not remove $data_dir/$slot" >&2
    return 2
  fi
  if [ "$rm_rc" -ne 0 ]; then
    echo "ge-zero-release: could not remove stopped zero-$slot" >&2
    return 2
  fi
}

# Record a standby the next pass must tear down and re-arm the check (STA-477); returns 1 and says so when the write fails.
mark_stale_standby() {
  stale_marker_checked=0
  [ ! -L "$stale_marker" ] && [ ! -L "$stale_marker.new" ] \
    && printf '%s\n' "$1" >"$stale_marker.new" 2>/dev/null \
    && mv "$stale_marker.new" "$stale_marker" && return 0
  rm -f "$stale_marker.new" 2>/dev/null
  echo "ge-zero-release: could not record stale standby zero-$1 in $stale_marker" >&2
  return 1
}

# Tear down a standby the swap gave up on, then let the slot that keeps serving restart and start it again.
abandon_standby() {
  local standby="$1" image="$2" other_image="$3" active="$4" rc=0
  teardown_slot "$standby" "$image" "$other_image" || rc=$?
  if [ "$rc" -eq 1 ]; then
    # A standby still running holds the change log; restarting the old slot would fight it for the log (STA-477).
    echo "ge-zero-release: zero-$standby still running; leaving $(slot_container "$active") at restart=no" >&2
    return 1
  fi
  # A stopped standby that rm could not remove holds nothing; the next swap's teardown removes it.
  restore_slot "$active"
}

# Restore one optional state file from saved contents during write_slot_state rollback.
restore_state_file() {
  local path="$1" present="$2" value="$3"
  if [ "$present" -eq 1 ]; then
    printf '%s\n' "$value" >"$path.bak" && mv "$path.bak" "$path" || rm -f "$path.bak"
  else
    rm -f "$path"
  fi
}

# Stage each state file via temp+mv and make active-slot the last commit step, rolling back on failure.
write_slot_state() {
  local old_active="$1" new_slot="$2" new_image="$3" prev_image="$4" new_lineage="$5" prev_lineage="$6"
  local blue_img="$prev_image" green_img="$prev_image"
  local had_env=0 old_env="" had_slot=0 old_slot="" had_prev=0 old_prev="" had_act=0 old_act=""
  [ -f "$config_dir/.env" ] && { had_env=1; old_env="$(cat "$config_dir/.env" 2>/dev/null || true)"; }
  [ -f "$config_dir/active-slot" ] && { had_slot=1; old_slot="$(cat "$config_dir/active-slot" 2>/dev/null || true)"; }
  [ -f "$config_dir/previous-lineage" ] && { had_prev=1; old_prev="$(cat "$config_dir/previous-lineage" 2>/dev/null || true)"; }
  [ -f "$config_dir/active-lineage" ] && { had_act=1; old_act="$(cat "$config_dir/active-lineage" 2>/dev/null || true)"; }
  if [ "$new_slot" = blue ]; then blue_img="$new_image"; else green_img="$new_image"; fi

  if ! printf '%s|%s|%s|%s\n' "$new_slot" "$old_active" "$prev_image" "$new_lineage" >"$config_dir/pending-retire.new" \
    || ! printf 'GE_ZERO_BLUE_IMAGE=%s\nGE_ZERO_GREEN_IMAGE=%s\n' "$blue_img" "$green_img" >"$config_dir/.env.new" \
    || ! printf '%s\n' "$new_slot" >"$config_dir/active-slot.new"; then
    rm -f "$config_dir/pending-retire.new" "$config_dir/.env.new" "$config_dir/active-slot.new"
    return 1
  fi
  if [ -n "$new_lineage" ]; then
    if ! printf '%s\n' "$prev_lineage" >"$config_dir/previous-lineage.new" \
      || ! printf '%s\n' "$new_lineage" >"$config_dir/active-lineage.new"; then
      rm -f "$config_dir/pending-retire.new" "$config_dir/.env.new" "$config_dir/active-slot.new" \
        "$config_dir/previous-lineage.new" "$config_dir/active-lineage.new"
      return 1
    fi
  fi

  if ! mv "$config_dir/pending-retire.new" "$config_dir/pending-retire" \
    || { [ -n "$new_lineage" ] && { ! mv "$config_dir/previous-lineage.new" "$config_dir/previous-lineage" \
      || ! mv "$config_dir/active-lineage.new" "$config_dir/active-lineage"; }; } \
    || ! mv "$config_dir/.env.new" "$config_dir/.env" \
    || ! mv "$config_dir/active-slot.new" "$config_dir/active-slot"; then
    rm -f "$config_dir/pending-retire.new" "$config_dir/.env.new" "$config_dir/active-slot.new" \
      "$config_dir/previous-lineage.new" "$config_dir/active-lineage.new" "$config_dir/pending-retire"
    restore_state_file "$config_dir/previous-lineage" "$had_prev" "$old_prev"
    restore_state_file "$config_dir/active-lineage" "$had_act" "$old_act"
    restore_state_file "$config_dir/.env" "$had_env" "$old_env"
    restore_state_file "$config_dir/active-slot" "$had_slot" "$old_slot"
    return 1
  fi
}

# Return verified new lineage on exact 1 addition, or "unknown" when indeterminate.
resolve_new_lineage() {
  local before="$1" added=""
  added="$(list_new_lineages "$before")"
  if [ -n "$added" ] && [ "$(printf '%s\n' "$added" | grep -c .)" -eq 1 ]; then
    printf '%s\n' "$added"
  else
    printf 'unknown\n'
  fi
}

# Set verified_new_lineage and prev_lineage to the pair zero-<slot> logs; without both, record $4 as the new one.
name_lineages() {
  local slot="$1" image="$2" other_image="$3" fallback="$4" named="" written="" logged="" new="" source="" missing=""
  named="$(slot_log_lineages "$slot" "$image" "$other_image")"
  written="$(lineages_after "$named" 'setting up backup to')"
  logged="$(tail -n 1 <<<"$written")"
  new="$(existing_lineage "$logged")"
  # A restarted standby can restore its own backup, so the source is the last copy it never wrote.
  source="$(existing_lineage "$(lineages_after "$named" 'restoring replica from' | grep -vxF -- "$written" | tail -n 1)")"
  if [ -n "$new" ] && [ -n "$source" ]; then
    verified_new_lineage="$new"
    prev_lineage="$source"
    return 0
  fi
  # Review note (2026-12-04): a named backup is not recorded without its source. The prune would then keep
  # the older record and delete a second new folder, which is the real source.
  [ -z "$logged" ] || [ "$logged" = "$fallback" ] || fallback=unknown
  verified_new_lineage="$fallback"
  # A copy numbered between the recorded active one and the new one (an active restart) may be the source.
  if lineage_known "$fallback" && lineage_known "$prev_lineage" && list_lineages | awk -v lo="$prev_lineage" -v hi="$fallback" \
    '/^[0-9]+$/ && $0 + 0 > lo + 0 && $0 + 0 < hi + 0 { found = 1 } END { exit !found }'; then
    prev_lineage=unknown
  fi
  lineage_known "$fallback" && lineage_known "$prev_lineage" && return 0
  [ -n "$new" ] || missing="backup"
  [ -n "$source" ] || missing="${missing:+$missing or }restore source"
  echo "ge-zero-release: zero-$slot log gave no usable $missing lineage; litestream prune skipped this release" >&2
}

# Pull, warm, redirect traffic to standby, and commit slot state; sets verified_new_lineage.
swap_to_standby() {
  local active="$1" standby="$2" new_image="$3" current_image="$4"
  local keep_image="${current_image:-$new_image}" pre_lineages="" prev_lineage=""
  local live_port="" standby_port="" running_standby=""
  verified_new_lineage=""
  standby_port="$(slot_port "$standby")"
  live_port="$(redirected_port)" || return 2
  prev_lineage="$(cat "$config_dir/active-lineage" 2>/dev/null || true)"
  if [ "$live_port" = "$standby_port" ]; then
    running_standby="$(compose_with_images "$standby" "$new_image" "$keep_image" ps --status running --format '{{.Image}}' "zero-$standby" 2>/dev/null || true)"
    if [ "$running_standby" = "$new_image" ]; then
      if ! slot_ready "$standby"; then
        if ! wait_healthy "$standby" "$new_image" "$keep_image"; then
          if rollback_redirect "$active"; then
            abandon_standby "$standby" "$new_image" "$keep_image" "$active" || mark_stale_standby "$standby"
          else
            echo "ge-zero-release: redirect rollback failed; keeping serving zero-$standby" >&2
          fi
          return 1
        fi
      fi
      name_lineages "$standby" "$new_image" "$keep_image" unknown
      if ! write_slot_state "$active" "$standby" "$new_image" "$keep_image" "$verified_new_lineage" "$prev_lineage"; then
        if rollback_redirect "$active"; then
          abandon_standby "$standby" "$new_image" "$keep_image" "$active" || { mark_stale_standby "$standby"; return 1; }
        else
          echo "ge-zero-release: redirect rollback failed; keeping serving zero-$standby" >&2
        fi
        rm -f "$stale_marker" 2>/dev/null || true
        return 1
      fi
      rm -f "$stale_marker" 2>/dev/null || true
      return 0
    fi
    if [ "$active" = legacy ]; then
      "$nft_bin" delete table inet ge_zero_redirect >/dev/null 2>&1 || return 1
    else
      apply_redirect "$(slot_port "$active")" >/dev/null 2>&1 || return 1
    fi
    abandon_standby "$standby" "$new_image" "$keep_image" "$active" || { mark_stale_standby "$standby"; return 1; }
  fi

  compose_with_images "$standby" "$new_image" "$keep_image" pull "zero-$standby" \
    || docker image inspect "$new_image" >/dev/null 2>&1 || return 1
  local ps_out=""
  ps_out="$(compose_with_images "$standby" "$new_image" "$keep_image" ps --all --format '{{.Image}}' "zero-$standby" 2>/dev/null)" || return 1
  if [ -n "$ps_out" ]; then
    teardown_slot "$standby" "$new_image" "$keep_image" || return 1
  else
    [ ! -L "$data_dir/$standby" ] || return 1
    rm -rf "$data_dir/$standby" || { echo "ge-zero-release: could not remove $data_dir/$standby" >&2; return 1; }
  fi
  ensure_slot_dir "$data_dir/litestream" && ensure_slot_dir "$data_dir/$standby" || return 1
  # Review (2026-12-05), shown invalid: a marker that cannot be written stops the swap before green starts;
  # /run is root-owned, so a symlink there is tampering, and failed-image is keyed per release attempt,
  # so the next Deploy run retries the image. Dated on purpose: CLAUDE.md Git rule 8 keeps this note here.
  mark_stale_standby "$standby" || return 1
  pre_lineages="$(list_lineages)"
  # Zero ends the old slot once the standby takes the change log; a Docker restart would take it back (STA-477).
  # Review (2026-12-05), shown invalid: with no ge-zero-zero-1 left, refusing keeps the blue that serves
  # running; going ahead would leave it at unless-stopped to take the change log back from green (STA-477).
  if ! set_slot_restart "$active" no; then
    rm -f "$stale_marker" 2>/dev/null || true
    return 1
  fi
  # Nothing serves 4848 from the takeover until the standby is healthy; restarting the old slot here is STA-477 itself.
  # Twice: on 2026-12-01 one exit, which Docker restarted, rolled back a good image.
  # A failed abandon keeps the stale marker, so the retry pass's cleanup gives the active slot back.
  if ! wait_healthy "$standby" "$new_image" "$keep_image" && ! wait_healthy "$standby" "$new_image" "$keep_image"; then
    abandon_standby "$standby" "$new_image" "$keep_image" "$active" || return 1
    rm -f "$stale_marker" 2>/dev/null || true
    return 1
  fi
  if ! apply_redirect "$standby_port"; then
    abandon_standby "$standby" "$new_image" "$keep_image" "$active" || return 1
    rm -f "$stale_marker" 2>/dev/null || true
    return 1
  fi
  name_lineages "$standby" "$new_image" "$keep_image" "$(resolve_new_lineage "$pre_lineages")"
  if ! write_slot_state "$active" "$standby" "$new_image" "$keep_image" "$verified_new_lineage" "$prev_lineage"; then
    verified_new_lineage=""
    if rollback_redirect "$active"; then
      abandon_standby "$standby" "$new_image" "$keep_image" "$active" || return 1
    else
      echo "ge-zero-release: redirect rollback failed; keeping serving zero-$standby" >&2
    fi
    rm -f "$stale_marker" 2>/dev/null || true
    return 1
  fi
  rm -f "$stale_marker" 2>/dev/null || true
  return 0
}

# Stop and delete the retired container and its slot working directory.
retire_active_slot() {
  local active="$1" active_image="${2:-}" new_image="${3:-}" stop_rc=0 rm_rc=0 running=""
  if [ "$active" = legacy ]; then
    docker stop ge-zero-zero-1 >/dev/null 2>&1 || stop_rc=$?
    docker rm -f ge-zero-zero-1 >/dev/null 2>&1 || rm_rc=$?
    if ! running="$(slot_state legacy)" || [ -n "$running" ]; then
      echo "ge-zero-release: could not stop ge-zero-zero-1; keeping legacy replica files" >&2
      return 1
    fi
    rm -rf "$data_dir/replica.db" "$data_dir/replica.db-"* "$data_dir/published.fingerprint"
  else
    teardown_slot "$active" "${active_image:-$new_image}" "$new_image"
  fi
}

# Tear down the standby a pre-redirect crash left; the marker goes only once that teardown and restore succeed.
cleanup_stale_standby() {
  local target_standby="$1" current="$2" active="$3" recorded=""
  [ "$stale_marker_checked" -eq 0 ] && [ ! -s "$config_dir/pending-retire" ] || return 0
  stale_marker_checked=1
  [ -s "$stale_marker" ] && [ ! -L "$stale_marker" ] || return 0
  recorded="$(cat "$stale_marker" 2>/dev/null || true)"
  if [ "$recorded" = "$target_standby" ] && ! abandon_standby "$target_standby" "$current" "$current" "$active"; then
    # The active slot may still be down at restart=no, so the retry pass tries again (STA-477).
    # Review note: no new timer; the marker asks apply_once for the failure-only retry pass (CLAUDE.md
    # Code rule 11), which stops on the first success. A bound would leave Zero down.
    stale_marker_checked=0
    echo "ge-zero-release: stale standby $target_standby cleanup failed; retrying in ${retry}s" >&2
    return 0
  fi
  if ! rm -f "$stale_marker" 2>/dev/null || [ -e "$stale_marker" ]; then
    echo "ge-zero-release: cannot remove ge-zero-stale-standby marker" >&2
  fi
}

# Reconcile traffic redirect and one bounded deferred retirement when active slot runs the target image.
reconcile_active_slot() {
  local active_slot="$1" standby="$2" current="$3" running="$4"
  local live_port="" active_port="" retire_entry="" target_slot="" old_slot="" old_image="" verified_new_lineage=""
  live_port="$(redirected_port)" || return 0
  if [ "$active_slot" = legacy ]; then
    if [ "$live_port" = "$(slot_port green)" ]; then
      rollback_redirect legacy || return 0
      abandon_standby green "$current" "$current" legacy || mark_stale_standby green
    elif [ "$live_port" = "$(slot_port blue)" ] \
      && [ -z "$(read_env_var GE_ZERO_IMAGE)" ] \
      && [ -n "$(read_env_var GE_ZERO_BLUE_IMAGE)" ]; then
      printf '%s\n' blue >"$config_dir/active-slot.new" \
        && mv "$config_dir/active-slot.new" "$config_dir/active-slot" \
        || { rm -f "$config_dir/active-slot.new"; return 0; }
      active_slot="blue"
    fi
  else
    active_port="$(slot_port "$active_slot")"
    if [ "$live_port" != "$active_port" ]; then
      apply_redirect "$active_port" || return 0
      if [ -n "$live_port" ]; then
        abandon_standby "$standby" "$current" "$current" "$active_slot" || mark_stale_standby "$standby"
      fi
    fi
  fi
  cleanup_stale_standby "$standby" "$current" "$active_slot"
  if [ -s "$config_dir/pending-retire" ]; then
    retire_entry="$(cat "$config_dir/pending-retire" 2>/dev/null || true)"
    IFS='|' read -r target_slot old_slot old_image verified_new_lineage <<<"$retire_entry"
    # Review (2026-12-17), shown invalid: dropping the record before this one try is kept. A retired blue or green
    # slot is the next swap's standby, whose pre-start teardown removes it, and a retired legacy container stays
    # at restart=no, holding no change log.
    rm -f "$config_dir/pending-retire"
    if [ "$target_slot" = "$active_slot" ] && [ -n "$old_slot" ] && [ "$old_slot" != "$active_slot" ]; then
      if retire_active_slot "$old_slot" "$old_image" "$current"; then
        prune_images
        prune_lineages "$verified_new_lineage"
      else
        echo "ge-zero-release: deferred retirement of $old_slot failed; clearing pending-retire" >&2
      fi
    fi
  fi
  # Every pass answers its write: a new attempt at the running image, a rerun, or the start pass.
  retry_pass=0
  report "$running"
}

# Apply a parsed zero.json release while holding the exclusive swap lock.
apply_locked() {
  local image="$1" release="$2" running="$3" token="$4" registry="$5"
  local active_slot current standby verified_new_lineage="" live_port=""
  active_slot="$(cat "$config_dir/active-slot" 2>/dev/null || true)"
  case "$active_slot" in
    blue) current="$(read_env_var GE_ZERO_BLUE_IMAGE)"; standby="green" ;;
    green) current="$(read_env_var GE_ZERO_GREEN_IMAGE)"; standby="blue" ;;
    *) active_slot="legacy"; current="$(read_env_var GE_ZERO_IMAGE)"; [ -n "$current" ] || current="$(read_env_var GE_ZERO_BLUE_IMAGE)"; standby="green" ;;
  esac

  # Review (2026-12-17), shown invalid: this acknowledges the configured digest without a health check. The report
  # keeps Zero from being older than the web, which an unchanged digest already ensures; a down Zero is served by
  # REST and restarted by ge-zero.service, and a health gate here is a new Deploy refusal (CLAUDE.md Code 14).
  if [ "$image" = "$current" ]; then
    reconcile_active_slot "$active_slot" "$standby" "$current" "$running"
    return 0
  fi
  # A swap that died or failed mid-way left the active slot at restart=no; give it back before anything else.
  if live_port="$(redirected_port)" && [ "$live_port" != "$(slot_port "$standby")" ]; then
    cleanup_stale_standby "$standby" "$current" "$active_slot"
  fi
  if [ "$release" = "$(cat "$config_dir/failed-image" 2>/dev/null)" ]; then
    live_port="$(redirected_port)" || return 0
    # A digest that already failed is skipped until a new release or attempt; traffic left on the standby is retried.
    [ "$live_port" = "$(slot_port "$standby")" ] || { retry_pass=0; return 0; }
  fi
  printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "$registry" >/dev/null 2>&1 \
    || { report "registry login failed; keeping $current"; return 0; }

  prune_images
  local swap_rc=0
  swap_to_standby "$active_slot" "$standby" "$image" "$current" || swap_rc=$?
  if [ "$swap_rc" -eq 0 ]; then
    # Redirect now points at the standby slot; report before draining the old slot and pruning.
    retry_pass=0
    report "$running"
    if retire_active_slot "$active_slot" "$current" "$image"; then
      rm -f "$config_dir/pending-retire"
    fi
    prune_images
    prune_lineages "$verified_new_lineage"
  elif [ "$swap_rc" -eq 2 ]; then
    echo "ge-zero-release: transient nftables probe failure; will retry $image" >&2
  else
    # The recorded digest waits for a new release or attempt; traffic still on the standby is left to the retry.
    if live_port="$(redirected_port)" && [ "$live_port" != "$(slot_port "$standby")" ]; then
      printf '%s\n' "$release" >"$config_dir/failed-image" && retry_pass=0
    fi
    if [ -n "$current" ]; then
      report "could not start $image; keeping $current"
    else
      report "could not start $image; Zero may be down"
    fi
  fi
}

# Apply zero.json once; returns 0 whatever happens. The pass runs again unless it reached a finished
# outcome, which clears retry_pass before its last report.
apply_once() {
  retry_pass=1
  # ge-zero.service writes zero.env on its first good start and announces nothing, so the retry pass looks again.
  [ -s "$config_dir/zero.env" ] || return 0
  # Read zero.json under the lock, so a pass that waited applies the release named now, not before.
  exec 9>"$lock_file"
  if acquire_lock; then
    apply_read
  fi
  exec 9>&-
  # A teardown or restore the marker records, or a failed retirement pending-retire records, is still owed
  # (STA-477); the retry pass's reconcile tries that retirement once more and drops the record.
  [ ! -s "$stale_marker" ] && [ ! -s "$config_dir/pending-retire" ] || retry_pass=1
  return 0
}

# Read and parse zero.json, then apply it; the caller holds the swap lock.
apply_read() {
  local bucket registry project token body status image attempt release running parsed commit
  bucket="$(attribute ge-zero-release-bucket)" || return 0
  registry="$(attribute ge-zero-registry)" || return 0
  project="$(request "$request_seconds" -fsS -H 'Metadata-Flavor: Google' "$md/project/project-id")" || return 0
  token="$(access_token)" || return 0
  body="$(request "$request_seconds" -sS -w '%{http_code}' -H @<(bearer "$token") "$storage/storage/v1/b/$bucket/o/zero.json?alt=media")" || return 0
  status="${body: -3}" body="${body%???}"
  # 404: nothing is released yet, and the first write wakes this agent.
  [ "$status" = 404 ] && { retry_pass=0; return 0; }
  [ "$status" = 200 ] || { echo "ge-zero-release: gs://$bucket/zero.json answered HTTP $status" >&2; return 0; }
  parsed="$(jq -er --arg p "$registry/$project/ge/zero@sha256:" '
    (.image | select(type == "string" and startswith($p) and (.[($p | length):] | test("\\A[0-9a-f]{64}\\z")))) as $img |
    ($img + "|" + ((.attempt | select(type == "string" and test("\\A[0-9A-Za-z.-]{1,64}\\z"))) // "") + "|"
      + ((.commit | select(type == "string" and test("\\A[0-9a-f]{40}\\z"))) // ""))
  ' <<<"$body")" || { retry_pass=0; report "zero.json names no zero digest; keeping the running image"; return 0; }
  IFS='|' read -r image attempt commit <<<"$parsed"
  release="$image $commit $attempt"
  running="running $image${attempt:+ attempt $attempt}"
  GE_ZERO_LOCK_HELD=1 apply_locked "$image" "$release" "$running" "$token" "$registry"
}

# startup.sh:86-91 installs this file; ge-zero-release.service ExecStart is line 116.
# The agent runs only when this file is executed. Sourcing defines the functions.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
case "${1:-}" in
  --lock-fd) acquire_lock 9<&9; exit $? ;;
  --ensure-slot-dirs) ensure_slot_dir "$data_dir/litestream" && ensure_slot_dir "$data_dir/${2:?slot required}"; exit $? ;;
  --retire-legacy) retire_active_slot legacy; exit $? ;;
  --hold-restart) with_swap_lock hold_running_slot "${2:?slot required}"; exit $? ;;
  --restore-restart) with_swap_lock restore_slot "${2:?slot required}"; exit $? ;;
  --slot-up) state="$(slot_state "${2:?slot required}")" || exit 2; [ -n "$state" ]; exit $? ;;
  --clear-redirect) rollback_redirect legacy; exit $? ;;
  --redirect) with_swap_lock apply_redirect "$(slot_port "${2:?slot required}")"; exit $? ;;
  # start.sh's readiness wait: a slot that fails it leaves its log in the journal, as wait_healthy does.
  --wait-ready) slot_ready "${2:?slot required}" && exit 0
    echo "ge-zero-release: zero-$2 is not ready; log of $(slot_container "$2"):" >&2
    docker logs "$(slot_container "$2")" >&2; exit 1 ;;
  --once) apply_once; exit 0 ;;
esac
# Read the current release at startup and after each batch of notifications.
apply_once
while :; do
  if [ "$retry_pass" = 1 ]; then
    # polling-allowed: retry <shell> failure-only wait before a pass that did not finish runs again
    sleep "$retry"
  elif ! wait_for_change; then
    # polling-allowed: retry <shell> failure-only wait before a pull that failed is asked again
    sleep "$retry"
    continue
  fi
  apply_once
done
fi
