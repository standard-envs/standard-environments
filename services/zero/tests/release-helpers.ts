import assert from 'node:assert/strict';
import {accessSync, closeSync, constants, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, readlinkSync, rmSync, statSync, symlinkSync, writeFileSync, writeSync} from 'node:fs';
import {spawn, spawnSync, type SpawnSyncReturns} from 'node:child_process';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';

export const REGISTRY = 'us-east1-docker.pkg.dev/general-envs-poc-20260824/ge';
export const OLD = `${REGISTRY}/zero@sha256:${'a'.repeat(64)}`;
export const NEW = `${REGISTRY}/zero@sha256:${'b'.repeat(64)}`;
export const THIRD = `${REGISTRY}/zero@sha256:${'c'.repeat(64)}`;
/** Lineage folder names shaped as Zero writes them (a millisecond each), oldest first. */
export const LIN = {oldest: '1796000000001', prev: '1796000000002', active: '1796000000003', rotated: '1796000000004',
  green: '1796000000005', blue: '1796000000006'} as const;
export const script = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url).pathname;
export const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
/** One-shot hang bound for a hook wait (2026-12-05) and a script spawn (2026-12-06).
 * These dates name the incidents for this cap and stay beside it. */
export const hookTimeoutMs = 5000;
/** Kill deadline for one release-script spawn. Hung scripts blocked node, then spun on as 13 orphans at 40% CPU (2026-12-06).
 * The dated incident stays: CLAUDE.md Code rule 12 requires one beside every cap. */
export const scriptTimeoutMs = 10000;
/** Exit status of the spawnScript and runBash wrappers after they kill a script at its deadline.
 * No release script or stub exits with it. */
export const deadlineStatus = 124;

/** Perl that runs bash in its own process group and relays its output until every holder closes the pipes.
 * At the deadline it kills that group and exits with deadlineStatus, even after bash has exited. */
const GROUP_DEADLINE = 'use Time::HiRes qw(alarm); use IO::Select; my $t = shift;'
  + ' pipe(my $or, my $ow) or die "pipe: $!"; pipe(my $er, my $ew) or die "pipe: $!"; my $pid = fork // die "fork: $!";'
  + ' if (!$pid) { setpgrp(0, 0); open STDOUT, ">&", $ow; open STDERR, ">&", $ew; close $_ for $or, $er, $ow, $ew;'
  + ' exec @ARGV or exit 127 }'
  + ` close $ow; close $ew; $SIG{ALRM} = sub { kill "KILL", -$pid; waitpid $pid, 0; exit ${deadlineStatus} }; alarm $t;`
  + ' my $sel = IO::Select->new($or, $er); while ($sel->count) { for my $fh ($sel->can_read) {'
  + ' my $n = sysread $fh, my $buf, 65536; $n ? syswrite($fh == $or ? \\*STDOUT : \\*STDERR, $buf) : $sel->remove($fh) } }'
  + ' waitpid $pid, 0; alarm 0; kill($? & 127, $$) if $? & 127; exit($? >> 8);';

/** Run bash with args, its whole process tree killed at the deadline so a hung script fails its test instead of outliving it.
 * A killed script throws, with the spawn result as `result`, so a test cannot pass by reading only the state the script left. */
export function spawnScript(args: string[], env: NodeJS.ProcessEnv, {timeoutMs = scriptTimeoutMs, input}: {timeoutMs?: number; input?: string} = {}) {
  const res = spawnSync('/usr/bin/perl', ['-e', GROUP_DEADLINE, String(timeoutMs / 1000), 'bash', ...args], {encoding: 'utf8', env, input});
  // Review finding shown invalid: a script could exit 124 itself, but none in infra/zero or services/zero does (rg-checked 2026-12-06),
  // and a collision fails loudly with the deadline error instead of passing. A marker on a third pipe adds wrapper code for a case
  // no code has.
  if (res.status === deadlineStatus) throw Object.assign(new Error(`script outlived its ${timeoutMs} ms deadline`), {result: res});
  return res;
}

/** True when pid is still scheduled. A zombie has exited and is not running. */
export function isRunning(pid: number): boolean {
  try {
    process.kill(pid, 0);
  } catch {
    return false;
  }
  const state = spawnSync('ps', ['-o', 'state=', '-p', String(pid)], {encoding: 'utf8'}).stdout.trim();
  return state !== '' && !state.startsWith('Z');
}

/** Run bash in its own process group and kill that group at the deadline. */
export function runBash(args: readonly string[], env: NodeJS.ProcessEnv, timeoutMs = hookTimeoutMs): SpawnSyncReturns<string> {
  const wrapper = `
import {spawn} from 'node:child_process';
const ms = Number(process.argv[1]);
// inherit writes into this wrapper's pipes. spawnSync reads them, so echo returns stdout rather than null.
const child = spawn(process.argv[2], process.argv.slice(3), {detached: true, stdio: 'inherit'});
let timedOut = false;
/** Kill the detached bash group. A full capture buffer otherwise leaves it running. */
const killGroup = () => {
  if (child.pid !== undefined) {
    try { process.kill(-child.pid, 'SIGKILL'); } catch { /* the group is already gone */ }
  }
};
process.on('SIGTERM', /** Kill the group when a full capture buffer ends this process. */ () => {
  killGroup();
  process.exit(1);
});
const timer = setTimeout(/** Kill the process group when the deadline passes. */ () => {
  timedOut = true;
  killGroup();
}, ms);
child.on('close', /** Exit the deadline status when the deadline fired, otherwise the child status. */ code => {
  clearTimeout(timer);
  process.exit(timedOut ? ${deadlineStatus} : (code ?? 1));
});
`;
  return spawnSync(process.execPath, ['--input-type=module', '-e', wrapper, String(timeoutMs), 'bash', ...args],
    {encoding: 'utf8', env});
}

/** Unblock a waiting reader. A fifo with no reader returns without blocking. */
export function unblockFifo(gate: string): void {
  try {
    const fd = openSync(gate, constants.O_WRONLY | constants.O_NONBLOCK);
    try { writeSync(fd, 'go\n'); } finally { closeSync(fd); }
  } catch { /* the child is already gone, so nothing is blocked in read */ }
}

/** Host tools the scripts may run. docker, nft, and curl are never linked, so a missing stub cannot reach them. */
const HOST_TOOLS = ['awk', 'base64', 'basename', 'bash', 'cat', 'chmod', 'comm', 'cp', 'cut', 'date', 'diff', 'dirname',
  'find', 'flock', 'grep', 'head', 'id', 'install', 'jq', 'ln', 'ls', 'mkdir', 'mkfifo', 'mktemp', 'mv', 'paste',
  'python3', 'readlink', 'rm', 'sed', 'sort', 'stat', 'tail', 'tee', 'timeout', 'touch', 'tr', 'uname', 'wc', 'xargs'];

/** True when path is an executable file. A directory shadow is not a tool. */
function isExecutableFile(path: string): boolean {
  try {
    if (!statSync(path).isFile()) return false;
    accessSync(path, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

/** Symlink absolute executable host tools into bin. docker, nft, and curl stay unresolved. */
export function linkHostTools(bin: string): void {
  const dirs = (process.env.PATH ?? '').split(':').filter(Boolean).map(dir => resolve(dir));
  for (const name of HOST_TOOLS) {
    // Homebrew's coreutils names GNU timeout gtimeout on macOS.
    const names = name === 'timeout' ? ['timeout', 'gtimeout'] : [name];
    const found = names.flatMap(candidate => dirs.map(dir => join(dir, candidate))).find(path => isExecutableFile(path));
    if (found !== undefined) symlinkSync(found, join(bin, name));
  }
  wrapHostTool(bin, 'python3', PYTHON_SEAM);
}

/** Put the flock signal in one VM bin. The serialize test is the only caller. */
function installFlockSeam(bin: string): void {
  const linked = join(bin, 'flock');
  const real = existsSync(linked) ? readlinkSync(linked) : '';
  if (existsSync(linked)) rmSync(linked);
  writeFileSync(linked, FLOCK_SEAM.replaceAll('__REAL__', real), {mode: 0o755});
}

/** Replace one linked host tool with a harness script that execs the real binary. */
function wrapHostTool(bin: string, name: string, body: string): void {
  const linked = join(bin, name);
  if (!existsSync(linked)) return;
  const real = readlinkSync(linked);
  rmSync(linked);
  writeFileSync(linked, body.replaceAll('__REAL__', real), {mode: 0o755});
}

/** python3 seam. A prune-deny file refuses one lineage; the release script never reads it. */
const PYTHON_SEAM = `#!/bin/bash
real='__REAL__'
if [ "\${1:-}" = - ] && [ -f "\${TEST_STATE:-}/prune-deny" ]; then
  script=$(cat)
  deny=$(tr -d '[:space:]' < "$TEST_STATE/prune-deny")
  case "$deny" in
    ''|*[!0-9]*) ;;
    *)
      case "$script" in
        *'def rmtree_at'*)
          # The injection sits on the def line. Rewording the docstring must not move it.
          script=$(printf '%s\\n' "$script" | awk -v deny="$deny" '$0 ~ /def rmtree_at/ { print; print "    if name == \\"" deny "\\":"; print "        raise OSError(13, \\"Permission denied\\")"; next } { print }')
          ;;
      esac
      ;;
  esac
  exec "$real" - "\${@:2}" <<<"$script"
fi
exec "$real" "$@"
`;

/** flock seam. The second call signals flock-wait, then takes the real lock. */
const FLOCK_SEAM = `#!/bin/bash
real='__REAL__'
if [ -n "\${TEST_STATE:-}" ]; then
  printf 'x\\n' >> "$TEST_STATE/flock-entered"
  if [ -p "$TEST_STATE/flock-wait" ]; then
    n=$(wc -l < "$TEST_STATE/flock-entered" | tr -d '[:space:]')
    if [ "$n" = 2 ]; then printf 'go\\n' > "$TEST_STATE/flock-wait"; fi
  fi
fi
if [ -n "$real" ] && [ -x "$real" ]; then exec "$real" "$@"; fi
exec python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX)'
`;

/** Export one stub as a bash function. Exit and exec stay in the subshell, and $$ is the script. */
function stubFunction(name: string, source: string): Record<string, string> {
  const body = source.replace(/^#![^\n]*\n/, '');
  return {[`BASH_FUNC_${name}%%`]: `() {  (\n${body}\n)\n}`};
}

type Slot = 'blue' | 'green' | 'legacy';

/** Curl stub body. A call without --max-time fails, except start.sh's, which ge-zero.service's TimeoutStartSec=900 ends;
 * curl-fails rejects every call, curl-fails-access only the secret fetch;
 * pulls answers each pull in turn, a TIMEOUT line with curl's 28; a header passed as -H @<file> is appended to curl-headers.
 * A reports-stall FIFO stalls each publish (--max-time ends it with 28); a slot port answers /keepalive while listening-<port> exists. */
function curlStub(): string {
  return `#!/usr/bin/env bash
test ! -f "$TEST_STATE/curl-fails" || exit 22
printf '%s\\n' "$*" >>"$TEST_STATE/curl-calls"
[[ " $* " == *" --max-time "* || "\${BASH_SOURCE[1]:-}" == */start.sh ]] || { echo "curl without --max-time: $*" >&2; exit 2; }
prev=; for a in "$@"; do [ "$prev" = -H ] && [ "\${a#@}" != "$a" ] && cat "\${a#@}" >>"$TEST_STATE/curl-headers"; prev="$a"; done
for url in "$@"; do :; done
case "$url" in
  */attributes/ge-zero-release-bucket) echo release-bucket ;;
  */attributes/ge-zero-registry) echo us-east1-docker.pkg.dev ;;
  */attributes/ge-zero-env-secret) echo env ;;
  */versions/latest:access) test ! -f "$TEST_STATE/curl-fails-access" || exit 22; echo '{"payload":{"data":"WkVST19BRFBXPTFcbgo="}}' ;;
  */project/project-id) echo general-envs-poc-20260824 ;;
  */default/token) echo '{"access_token":"tok"}' ;;
  */attributes/ge-release-report-topic) echo projects/general-envs-poc-20260824/topics/ge-dev-zero-release-reports ;;
  */attributes/ge-release-changes) echo projects/general-envs-poc-20260824/subscriptions/ge-dev-zero-release-changes ;;
  */o/zero.json?alt=media) if [ -f "$TEST_STATE/zero.json" ]; then cat "$TEST_STATE/zero.json"; printf 200; else printf 404; fi ;;
  *:publish)
    test ! -f "$TEST_STATE/reports-broken" || exit 22
    if [ -p "$TEST_STATE/reports-stall" ]; then [[ " $* " == *" --max-time "* ]] && exit 28; read -r _ <"$TEST_STATE/reports-stall"; fi
    echo report >>"$TEST_STATE/order"
    prev=; for a in "$@"; do [ "$prev" = --data ] && body="$a"; prev="$a"; done
    printf -- '--data %s vm=%s\\n' "$(jq -r '.messages[0].data' <<<"$body" | base64 --decode)" "$(jq -r '.messages[0].attributes.vm' <<<"$body")" >>"$TEST_STATE/reports" ;;
  *:pull)
    test -s "$TEST_STATE/pulls" || exit 22
    line="$(head -n 1 "$TEST_STATE/pulls")"; sed -i 1d "$TEST_STATE/pulls"
    [ "$line" != TIMEOUT ] || exit 28
    printf '%s\\n' "$line" ;;
  *:acknowledge) prev=; for a in "$@"; do [ "$prev" = --data ] && printf '%s\\n' "$a" >>"$TEST_STATE/acks"; prev="$a"; done ;;
  http://127.0.0.1:*/keepalive) port="\${url#http://127.0.0.1:}"; test -f "$TEST_STATE/listening-\${port%/keepalive}" || exit 7 ;;
  *) exit 99 ;;
esac
`;
}

/** Docker stub body modeling compose slot containers, images, and failures.
 * Each container start (create, start, restart) gets the next StartedAt nanosecond. */
function dockerStub(dockerFailsOn?: string): string {
  return `#!/usr/bin/env bash
started() { n=$(( $(cat "$TEST_STATE/starts" 2>/dev/null || echo 0) + 1 )); echo "$n" >"$TEST_STATE/starts"; echo "$n" >"$TEST_STATE/started-$1"; }
port_of() { case "$1" in zero-green) echo 24848 ;; zero-blue) echo 14848 ;; *) echo 4848 ;; esac; }
service=""
for arg in "$@"; do arg="\${arg#container=}"; case "$arg" in zero-blue|zero-green|ge-zero-zero-1) service="$arg" ;; "name=^/ge-zero-zero-1$") service="ge-zero-zero-1" ;;
  ge-zero-zero-blue-1|"name=^/ge-zero-zero-blue-1$") service=zero-blue ;;
  ge-zero-zero-green-1|"name=^/ge-zero-zero-green-1$") service=zero-green ;; esac; done
# Record whether the swap lock is held: 1 means the script holds it, 0 means it is free.
probe_lock() {
  [ -f "$TEST_STATE/probe-swap-lock" ] || return 0
  probed=0
  python3 -c 'import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)' "$(cat "$TEST_STATE/probe-swap-lock")" || probed=$?
  printf '%s\\n' "$probed" >"$TEST_STATE/probe-swap-lock-status"
}
if [ "$1" = login ]; then
  # Drain the piped token: under pipefail a writer sees a broken pipe when login exits unread.
  cat >/dev/null
  if [ -f "$TEST_STATE/signal-login" ]; then echo "HOOK_LOGIN"; fi
fi
case "$service" in
  zero-blue) image="\${GE_ZERO_BLUE_IMAGE-\$(sed -n 's/^GE_ZERO_BLUE_IMAGE=//p' "\$GE_ZERO_CONFIG_DIR/.env" 2>/dev/null | head -n 1)}" ;;
  zero-green) image="\${GE_ZERO_GREEN_IMAGE-\$(sed -n 's/^GE_ZERO_GREEN_IMAGE=//p' "\$GE_ZERO_CONFIG_DIR/.env" 2>/dev/null | head -n 1)}" ;;
  *) image="\${GE_ZERO_BLUE_IMAGE:-\${GE_ZERO_GREEN_IMAGE:-${OLD}}}" ;;
esac
printf '%s | %s\\n' "$*" "$image" >>"$TEST_STATE/docker-calls"
verb=""; for arg in "$@"; do case "$arg" in pull|up|logs|ps|stop|rm|update|start|inspect|events) verb="$arg" ;; esac; done
[ "$1 $2" = "image prune" ] && verb=prune
[ "$1 $2" = "image inspect" ] && { grep -qxF -- "$3" "$TEST_STATE/images"; exit; }
if [ -n "$verb" ] && [ -f "$TEST_STATE/kill-on" ] && [ "$verb" = "$(cat "$TEST_STATE/kill-on")" ]; then rm -f "$TEST_STATE/kill-on"; kill -KILL "$$"; exit 1; fi
[ "$verb" = up ] && [ ! -s "$GE_ZERO_CONFIG_DIR/zero.env" ] && exit 1
images="$TEST_STATE/images"
containers="$TEST_STATE/containers"
case "$verb" in
  update)
    test ! -f "$TEST_STATE/update-fails" || exit 1
    probe_lock
    if [ -f "$TEST_STATE/restore-fails-once" ] && [[ " $* " != *" --restart=no "* ]]; then rm -f "$TEST_STATE/restore-fails-once"; exit 1; fi
    case " $* " in *" --restart=no "*) echo no >"$TEST_STATE/policy-$service" ;; *) rm -f "$TEST_STATE/policy-$service" ;; esac
    if [ -f "$TEST_STATE/ps-fails-after-hold-$service" ] && [[ " $* " == *" --restart=no "* ]]; then mv "$TEST_STATE/ps-fails-after-hold-$service" "$TEST_STATE/ps-fails-$service"; fi
    if [ -f "$TEST_STATE/restarts-during-hold-$service" ] && [[ " $* " == *" --restart=no "* ]]; then mv "$TEST_STATE/restarts-during-hold-$service" "$TEST_STATE/restarting-$service"; fi
    exit 0 ;;
  start)
    echo "start:$service" >>"$TEST_STATE/order"
    if [ -f "$TEST_STATE/start-fails-once-$service" ]; then rm -f "$TEST_STATE/start-fails-once-$service"; exit 1; fi
    [ -f "$containers/$service.stopped" ] && mv "$containers/$service.stopped" "$containers/$service" && started "$service"
    exit 0 ;;
  ps)
    if [ -f "$TEST_STATE/ps-fails-$service" ]; then exit 1; fi
    # A restarting container is missing from a probe that filters on status=running alone.
    if [ -f "$TEST_STATE/restarting-$service" ] && [[ " $* " == *" status=running "* ]] && [[ " $* " != *" status=restarting "* ]]; then exit 0; fi
    ps_file=""
    if [ -f "$containers/$service" ]; then
      ps_file="$containers/$service"
    elif [[ " $* " == *" --all "* ]] && [ -f "$containers/$service.stopped" ]; then
      ps_file="$containers/$service.stopped"
    fi
    if [ -n "$ps_file" ]; then
      img="$(cat "$ps_file")"
      case " $* " in
        *"{{.State}}"*) [ -f "$TEST_STATE/restarting-$service" ] && echo restarting || echo running ;;
        *) printf '%s\\n' "$img" ;;
      esac
    fi
    exit 0 ;;
  inspect)
    case " $* " in
      *StartedAt*) [ -e "$containers/$service" ] || [ -e "$containers/$service.stopped" ] || exit 1
        [[ " $* " != *"{{.Id}}"* ]] || printf '%s ' "$service"
        printf '2026-12-17T10:00:00.%09dZ\\n' "$(cat "$TEST_STATE/started-$service" 2>/dev/null || echo 0)" ;;
      *) if [ -f "$TEST_STATE/restarting-$service" ]; then echo restarting; elif [ -f "$containers/$service" ]; then echo running; else echo exited; fi ;;
    esac
    exit 0 ;;
  events) [ -f "$TEST_STATE/never-starts-$service" ] || echo "container start $service"; exit 0 ;;
  logs)
    # The readiness stream: zero-cache's listening line, unless the test made it unready. A drained or listened-early
    # slot logged that line at its start (StartedAt), so only a follow from then sees it; a drained one stopped accepting.
    if [[ " $* " == *" --follow "* ]]; then
      prev=; for a in "$@"; do [ "$prev" = --since ] && since="$a"; prev="$a"; done
      if [ -f "$TEST_STATE/drained-$service" ] || [ -f "$TEST_STATE/listened-early-$service" ]; then
        [ -f "$TEST_STATE/drained-$service" ] || touch "$TEST_STATE/listening-$(port_of "$service")"
        [[ "$since" != 2026-12-17T10:* ]] || echo "zero-dispatcher listening at http://[::]:4848"
        exit 0
      fi
      [ -f "$TEST_STATE/unhealthy-$service" ] && { echo "zero log of $service, never listening"; exit 0; }
      # zero-cache logs the line once it listens, so its port answers /keepalive first, unless
      # drains-<service> has it drain just after the line.
      [ -f "$TEST_STATE/drains-$service" ] || touch "$TEST_STATE/listening-$(port_of "$service")"
      echo "zero-dispatcher listening at http://[::]:4848"
      exit 0
    fi
    [ -f "$TEST_STATE/log-$service" ] && { cat "$TEST_STATE/log-$service"; exit 0; }
    [ -f "$containers/$service" ] && echo "zero log of $(cat "$containers/$service")" || echo "zero log of $service (not started)"
    exit 0 ;;
  stop|rm)
    echo "$verb:$service" >>"$TEST_STATE/order"
    if [ "$verb" = stop ] && [ -f "$TEST_STATE/stop-fails-$service" ]; then exit 1; fi
    if [ "$verb" = rm ] && { [ -f "$TEST_STATE/stop-fails-$service" ] || [ -f "$TEST_STATE/rm-fails-$service" ]; }; then exit 1; fi
    rm -f "$TEST_STATE/restarting-$service"
    if [ -f "$TEST_STATE/stay-running-$service" ]; then exit 0; fi
    rm -f "$TEST_STATE/listening-$(port_of "$service")"
    if [ "$verb" = stop ] && [ -f "$TEST_STATE/symlink-litestream-on-stop" ]; then rm -rf "$GE_ZERO_DATA_DIR/litestream"; ln -s "$(cat "$TEST_STATE/symlink-litestream-on-stop")" "$GE_ZERO_DATA_DIR/litestream"; fi
    if [ "$verb" = stop ]; then
      [ -f "$containers/$service" ] && mv "$containers/$service" "$containers/$service.stopped"
    else
      rm -f "$containers/$service" "$containers/$service.stopped"
    fi
    exit 0 ;;
  prune)
    echo prune >>"$TEST_STATE/order"
    test ! -f "$TEST_STATE/prune-fails" || exit 1
    force=; all=; for arg in "$@"; do case "$arg" in -af|-fa) force=1; all=1 ;; -f|--force) force=1 ;; -a|--all) all=1 ;; esac; done
    [ -n "$force" ] || exit 1
    [ -n "$all" ] || exit 0
    cat "$containers"/* 2>/dev/null | sort -u >"$images.keep"
    grep -xFf "$images.keep" "$images" >"$images.new" || true
    mv "$images.new" "$images"; rm -f "$images.keep"; exit 0 ;;
  pull)
    test ! -f "$TEST_STATE/registry-down" || exit 1
    grep -qxF -- "$image" "$images" && exit 0
    limit=""; [ -f "$TEST_STATE/disk-images" ] && limit="$(cat "$TEST_STATE/disk-images")"
    if [ -n "$limit" ] && [ "$(wc -l <"$images" | tr -d ' ')" -ge "$limit" ]; then echo "failed to extract layer: no space left on device" >&2; exit 1; fi
    printf '%s\\n' "$image" >>"$images"; exit 0 ;;
  up)
    grep -qxF -- "$image" "$images" || { echo "No such image: $image" >&2; exit 1; }
    [ ! -f "$TEST_STATE/up-errors" ] || [ "$image" != "$(cat "$TEST_STATE/up-errors")" ] || exit 1
    probe_lock
    if [ -p "$TEST_STATE/up-gate-$service" ]; then
      echo "HOOK_UP_$service"
      echo "$service" >"$TEST_STATE/up-entered-$service"
      read -r _ <"$TEST_STATE/up-gate-$service" || true
      rm -f "$TEST_STATE/up-gate-$service"
    fi
    [ "$(cat "$containers/$service" 2>/dev/null)" = "$image" ] || started "$service"
    rm -f "$containers/$service.stopped"
    printf '%s\\n' "$image" >"$containers/$service"
    # Zero hands the change log to the slot that just started; the old one exits 14 and Docker restarts it unless its policy is no.
    for other in zero-blue zero-green ge-zero-zero-1; do
      [ "$other" != "$service" ] && [ -f "$containers/$other" ] && [ ! -f "$TEST_STATE/keeps-running-$other" ] || continue
      # A restart Docker already scheduled still fires; docker update does not cancel it, only stop does.
      if [ -f "$TEST_STATE/restarting-$other" ]; then echo "restart:$other" >>"$TEST_STATE/order"; started "$other"; continue; fi
      if [ "$(cat "$TEST_STATE/policy-$other" 2>/dev/null)" = no ]; then mv "$containers/$other" "$containers/$other.stopped"
      else echo "restart:$other" >>"$TEST_STATE/order"; started "$other"; fi
    done
    for other in zero-blue zero-green ge-zero-zero-1; do
      [ "$other" = "$service" ] || [ ! -f "$TEST_STATE/ps-fails-after-up-$other" ] || mv "$TEST_STATE/ps-fails-after-up-$other" "$TEST_STATE/ps-fails-$other"
    done
    if [ -f "$TEST_STATE/exits-once" ] && [ "$image" = "$(cat "$TEST_STATE/exits-once")" ]; then rm -f "$TEST_STATE/exits-once"; exit 1; fi
    if [ -f "$TEST_STATE/next-lineage" ]; then while IFS= read -r lin; do [ -n "$lin" ] && mkdir -p "$GE_ZERO_DATA_DIR/litestream/$lin"; done <"$TEST_STATE/next-lineage"; fi
    if [ -f "$TEST_STATE/kill-after-up-$service" ]; then rm -f "$TEST_STATE/kill-after-up-$service"; kill -KILL "$$"; exit 1; fi ;;
esac
test -z "${dockerFailsOn ?? ''}" || { grep -q -- "$image" <<<"${dockerFailsOn ?? ''}" && [ "$verb" = up ] && exit 1; }
exit 0
`;
}

/** Mv stub body. A recorded target (config-relative or absolute) fails once; every other rename is the host mv. */
function mvStub(): string {
  return `#!/usr/bin/env bash
target="\${!#}"
fail_target=""; [ -f "$TEST_STATE/fail-mv-target" ] && fail_target="$(cat "$TEST_STATE/fail-mv-target")"
if [ -n "$fail_target" ] && { [ "$target" = "$GE_ZERO_CONFIG_DIR/$fail_target" ] || [ "$target" = "$fail_target" ]; }; then
  rm -f "$TEST_STATE/fail-mv-target"
  echo "mv failed for $target" >&2
  exit 1
fi
exec /bin/mv "$@"
`;
}

/** Rm stub body. Stale-marker or one recorded path's deletion can fail; every other removal is the host rm. */
function rmStub(): string {
  return `#!/usr/bin/env bash
if [ -f "$TEST_STATE/rm-fails-path" ]; then
  for arg in "$@"; do
    if [ "$arg" = "$(cat "$TEST_STATE/rm-fails-path")" ]; then
      echo "rm failed for $arg" >&2
      exit 1
    fi
  done
fi
if [ -f "$TEST_STATE/rm-stale-fails" ]; then
  for arg in "$@"; do
    case "$arg" in
      *ge-zero-stale-standby)
        echo "rm failed for $arg" >&2
        exit 1 ;;
    esac
  done
fi
exec /bin/rm "$@"
`;
}

/** Nft stub body modeling atomic table updates, listing, and deletion. */
function nftStub(): string {
  return `#!/usr/bin/env bash
if [ "\${1:-}" = list ]; then
  test ! -f "$TEST_STATE/nft-list-fails" || { echo "nft list failed" >&2; exit 1; }
  test -f "$TEST_STATE/nft-rule" || { echo "Error: No such file or directory" >&2; exit 1; }
  cat "$TEST_STATE/nft-rule"
  exit 0
fi
if [ "\${1:-}" = delete ]; then
  test ! -f "$TEST_STATE/nft-delete-fails" || exit 1
  test -f "$TEST_STATE/nft-rule" || { echo "Error: No such file or directory" >&2; exit 1; }
  rm -f "$TEST_STATE/nft-rule" "$TEST_STATE/nft-port"
  exit 0
fi
rule=""; IFS= read -r -d '' rule || true
test ! -f "$TEST_STATE/nft-fails" || { echo "nft failed" >&2; exit 1; }
has_table=0
[ -f "$TEST_STATE/nft-rule" ] && has_table=1
while IFS= read -r line; do
  case "$line" in
    "add table inet ge_zero_redirect") has_table=1 ;;
    "create table inet ge_zero_redirect")
      [ "$has_table" -eq 0 ] || { echo "Error: Could not process rule: File exists" >&2; exit 1; }
      has_table=1 ;;
    "delete table inet ge_zero_redirect")
      [ "$has_table" -eq 1 ] || { echo "Error: No such file or directory" >&2; exit 1; }
      has_table=0 ;;
    "table inet ge_zero_redirect {")
      [ "$has_table" -eq 0 ] || { echo "Error: Could not process rule: File exists" >&2; exit 1; }
      has_table=1 ;;
  esac
done <<<"$rule"
port=""; [[ "$rule" =~ 'redirect to :'([0-9]+) ]] && port="\${BASH_REMATCH[1]}"
if [ -f "$TEST_STATE/nft-fail-on-port-$port" ]; then echo "nft failed for $port" >&2; exit 1; fi
echo "nft:$port" >>"$TEST_STATE/order"
printf '%s\\n' "$port" >"$TEST_STATE/nft-port"
printf '%s\\n' "$rule" >"$TEST_STATE/nft-rule"
if [ "\${GE_ZERO_KILL_NFT:-}" = 1 ]; then rm -f "$TEST_STATE/kill-on-nft"; kill -KILL "$$"; exit 1; fi
`;
}

/** A VM directory with stub curl, docker, and nft; models blue/green slots and nftables redirect. */
export function vm(zeroJson: string | undefined, dockerFailsOn?: string, initialSlot: Slot = 'blue') {
  const directory = mkdtempSync(join(tmpdir(), 'ge-zero-release-'));
  const bin = join(directory, 'bin');
  const config = join(directory, 'config');
  const dataDir = join(directory, 'data');
  const containers = join(directory, 'containers');
  mkdirSync(bin);
  mkdirSync(config);
  mkdirSync(dataDir);
  mkdirSync(containers);
  if (initialSlot === 'legacy') {
    writeFileSync(join(config, '.env'), `GE_ZERO_IMAGE=${OLD}\n`);
    writeFileSync(join(dataDir, 'replica.db'), 'legacy-replica');
    writeFileSync(join(dataDir, 'replica.db-wal'), 'legacy-wal');
    writeFileSync(join(dataDir, 'published.fingerprint'), 'legacy-fp');
    writeFileSync(join(containers, 'ge-zero-zero-1'), OLD);
  } else {
    writeFileSync(join(config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${OLD}\n`);
    writeFileSync(join(config, 'active-slot'), `${initialSlot}\n`);
    mkdirSync(join(dataDir, initialSlot));
    writeFileSync(join(dataDir, initialSlot, 'replica.db'), 'active-replica');
    writeFileSync(join(containers, `zero-${initialSlot}`), OLD);
  }
  mkdirSync(join(dataDir, 'litestream'));
  writeFileSync(join(config, 'zero.env'), 'ZERO_UPSTREAM_DB=postgres://zero\n', {mode: 0o600});
  if (zeroJson !== undefined) writeFileSync(join(directory, 'zero.json'), zeroJson);
  writeFileSync(join(directory, 'images'), `${OLD}\n`);
  linkHostTools(bin);
  // The same stub as a file too, for the readiness wait that runs docker under timeout, which cannot run a function.
  writeFileSync(join(bin, 'docker'), dockerStub(dockerFailsOn), {mode: 0o755});
  const functions = {...stubFunction('curl', curlStub()), ...stubFunction('docker', dockerStub(dockerFailsOn)),
    ...stubFunction('nft', nftStub()), ...stubFunction('mv', mvStub()), ...stubFunction('rm', rmStub())};
  /** Environment for every script spawn. PATH has no docker, nft, or curl, and GE_NFT_BIN names the function. */
  const spawnEnv = (extra: NodeJS.ProcessEnv = {}): NodeJS.ProcessEnv => ({...process.env, ...functions, PATH: bin,
    GE_ZERO_CONFIG_DIR: config, GE_ZERO_DATA_DIR: dataDir, GE_NFT_BIN: 'nft', GE_ZERO_RELEASE_BIN: script,
    GE_ZERO_MOCK_SLOT_DIR: '1', ...(existsSync(join(directory, 'kill-on-nft')) ? {GE_ZERO_KILL_NFT: '1'} : {}),
    TEST_STATE: directory, ...extra});

  /** One poll of the release script against this VM's stubs. */
  const run = () => spawnScript([script, '--once'], spawnEnv());
  /** Source the release script and call one function. The poller does not run. */
  const call = (name: string, ...args: string[]) => spawnScript(
    ['-c', 'source "$GE_ZERO_RELEASE_BIN"; set -uo pipefail; umask 077; "$1" "${@:2}"', 'call', name, ...args], spawnEnv());
  /** Source start.sh and call main. Sourcing does not run main by itself. */
  const start = (extra: NodeJS.ProcessEnv = {}) => spawnScript(
    ['-c', 'source "$1"; set -euo pipefail; umask 077; main', 'call', startScript], spawnEnv(extra));
  /** Call swap_to_standby or reconcile_active_slot for the zero.json this VM stored. */
  const locked = () => {
    const body = JSON.parse(readFileSync(join(directory, 'zero.json'), 'utf8')) as {image: string; commit?: string; attempt?: string};
    const slotFile = join(config, 'active-slot');
    const slot = existsSync(slotFile) ? readFileSync(slotFile, 'utf8').trim() : '';
    const envText = existsSync(join(config, '.env')) ? readFileSync(join(config, '.env'), 'utf8') : '';
    /** Return one .env assignment, or '' when the key is absent. */
    const envValue = (key: string) => envText.match(new RegExp(`^${key}=(.*)$`, 'm'))?.[1] ?? '';
    let active = 'legacy';
    let current = envValue('GE_ZERO_IMAGE') || envValue('GE_ZERO_BLUE_IMAGE');
    let standby = 'green';
    if (slot === 'blue' || slot === 'green') {
      active = slot;
      current = envValue(slot === 'green' ? 'GE_ZERO_GREEN_IMAGE' : 'GE_ZERO_BLUE_IMAGE');
      standby = slot === 'green' ? 'blue' : 'green';
    }
    const attempt = body.attempt ?? '';
    const running = `running ${body.image}${attempt ? ` attempt ${attempt}` : ''}`;
    const mode = body.image === current ? 'reconcile' : 'swap';
    const bash = [
      'source "$GE_ZERO_RELEASE_BIN"',
      'set -uo pipefail',
      'umask 077',
      'if [ "$6" = reconcile ]; then reconcile_active_slot "$1" "$2" "$4" "$5" || true',
      'else swap_to_standby "$1" "$2" "$3" "$4" || true',
      'fi',
    ].join('\n');
    return spawnScript(['-c', bash, 'call', active, standby, body.image, current, running, mode], spawnEnv());
  };
  /** Read a stub state file, or '' when absent. */
  const read = (file: string) => existsSync(join(directory, file)) ? readFileSync(join(directory, file), 'utf8') : '';
  return {
    run,
    call,
    start,
    locked,
    spawnEnv,
    /** Install the flock signal. Only the serialize test needs it. */
    installFlockSeam: () => installFlockSeam(bin),
    /** Remove flock so acquire_lock uses the python fallback. */
    dropFlock: () => {
      const linked = join(bin, 'flock');
      if (existsSync(linked)) rmSync(linked);
    },
    /** Return contents of config/.env. */
    env: () => readFileSync(join(config, '.env'), 'utf8'),
    /** Return trimmed active-slot name, or legacy when unset. */
    activeSlot: () => existsSync(join(config, 'active-slot')) ? readFileSync(join(config, 'active-slot'), 'utf8').trim() : 'legacy',
    /** Return the configured image digest for the active slot. */
    activeImage: () => {
      const slot = existsSync(join(config, 'active-slot')) ? readFileSync(join(config, 'active-slot'), 'utf8').trim() : '';
      let key = 'GE_ZERO_IMAGE';
      if (slot === 'green') key = 'GE_ZERO_GREEN_IMAGE';
      else if (slot === 'blue') key = 'GE_ZERO_BLUE_IMAGE';
      const match = readFileSync(join(config, '.env'), 'utf8').match(new RegExp(`^${key}=(.*)$`, 'm'));
      return match ? match[1] : '';
    },
    /** Return the port targeted by nftables redirect, or '' when absent. */
    nftPort: () => read('nft-port').trim(),
    /** Return the raw nftables rule installed by the stub. */
    nftRule: () => read('nft-rule'),
    /** Return running slot containers mapped to their configured image digest. */
    runningContainers: () => {
      const result: Record<string, string> = {};
      for (const name of ['zero-blue', 'zero-green', 'ge-zero-zero-1']) {
        const p = join(containers, name);
        if (existsSync(p)) result[name] = readFileSync(p, 'utf8').trim();
      }
      return result;
    },
    /** Return a slot container's Docker restart policy as the stub records it. */
    restartPolicy: (service: string) => read(`policy-${service}`).trim() || 'unless-stopped',
    /** Fail every docker update so no restart policy can be changed. */
    failUpdate: () => writeFileSync(join(directory, 'update-fails'), ''),
    /** Fail the next docker update that sets any policy other than no. */
    failRestoreOnce: () => writeFileSync(join(directory, 'restore-fails-once'), ''),
    /** Return true when a path exists inside the VM data directory. */
    dataExists: (rel: string) => existsSync(join(dataDir, rel)),
    /** Seed a Litestream lineage directory and optionally mark it active. */
    seedLineage: (name: string, active = false) => {
      mkdirSync(join(dataDir, 'litestream', name), {recursive: true});
      writeFileSync(join(dataDir, 'litestream', name, 'snapshot.ltx'), 'ltx');
      if (active) writeFileSync(join(config, 'active-lineage'), `${name}\n`);
    },
    /** Give a service's compose log these messages, shaped as zero-cache writes them. */
    logMessages: (service: string, ...messages: string[]) => writeFileSync(join(directory, `log-${service}`), messages
      .map(/** One compose log line. */ message => `${service}-1  | {"level":"INFO","worker":"change-streamer","message":"${message}"}\n`).join('')),
    /** Return a recorded lineage state file, trimmed. */
    lineage: (name: 'active' | 'previous') => readFileSync(join(config, `${name}-lineage`), 'utf8').trim(),
    /** Configure the docker stub to create new lineage dir(s) on the next up. */
    nextLineage: (...names: string[]) => writeFileSync(join(directory, 'next-lineage'), `${names.join('\n')}\n`),
    /** Configure the docker stub to fail ps enumeration on a service container. */
    failPs: (service: string) => writeFileSync(join(directory, `ps-fails-${service}`), ''),
    /** Refuse prune of one lineage through the test python seam. */
    lockLineage: (name: string) => {
      writeFileSync(join(directory, 'prune-deny'), `${name}\n`);
    },
    /** Drop the prune refusal so cleanup can delete that lineage. */
    unlockLineage: (name: string) => {
      const deny = join(directory, 'prune-deny');
      if (existsSync(deny) && readFileSync(deny, 'utf8').trim() === name) rmSync(deny);
    },
    /** Return recorded docker CLI invocations. */
    calls: () => read('docker-calls'),
    /** Return each published report as a `--data <text> vm=<vm>` line. */
    reports: () => read('reports'),
    /** Write a new zero.json release descriptor for the next pass. */
    release: (body: string) => writeFileSync(join(directory, 'zero.json'), body),
    /** Fail report publishes from the release agent. */
    breakReports: () => writeFileSync(join(directory, 'reports-broken'), ''),
    /** Stall report publishes: a FIFO nobody writes, so only a deadline ends the call. */
    stallReports: () => assert.equal(spawnSync('mkfifo', [join(directory, 'reports-stall')]).status, 0),
    /** Fail all nftables operations in the stub. */
    breakNft: () => writeFileSync(join(directory, 'nft-fails'), ''),
    /** Return recorded curl CLI invocations. */
    curls: () => read('curl-calls'),
    /** Remove config/zero.env to simulate a pre-bootstrap VM. */
    withoutBootstrap: () => rmSync(join(config, 'zero.env')),
    /** Create config/zero.env to simulate completed secret bootstrap. */
    bootstrap: () => writeFileSync(join(config, 'zero.env'), 'ZERO_UPSTREAM_DB=postgres://zero\n', {mode: 0o600}),
    /** SIGKILL the release poller when docker reaches the named verb. */
    killAt: (verb: string) => writeFileSync(join(directory, 'kill-on'), verb),
    /** SIGKILL the release poller immediately after compose up starts the named service. */
    killAfterUp: (service: string) => writeFileSync(join(directory, `kill-after-up-${service}`), ''),
    /** Fail nftables list probes without blocking rule writes. */
    failNftList: () => writeFileSync(join(directory, 'nft-list-fails'), ''),
    /** Restore nftables list probes after testing transient probe failures. */
    fixNftList: () => rmSync(join(directory, 'nft-list-fails'), {force: true}),
    /** Fail rm deletions targeting ge-zero-stale-standby independently of user privileges. */
    failStaleRm: () => writeFileSync(join(directory, 'rm-stale-fails'), ''),
    /** Fail rm of a slot's working folder, leaving its files, as an I/O error or an immutable file would. */
    failWipe: (slot: string) => writeFileSync(join(directory, 'rm-fails-path'), join(dataDir, slot)),
    /** Configure the nft stub to SIGKILL the poller immediately after updating rules. */
    killAtNft: () => writeFileSync(join(directory, 'kill-on-nft'), ''),
    /** Configure the docker stub to fail stop/rm on a specific service container. */
    breakTeardown: (service: string) => writeFileSync(join(directory, `stop-fails-${service}`), ''),
    /** Keep a container running when another slot starts, as a Zero that has not handed over the change log yet. */
    keepsRunning: (service: string) => writeFileSync(join(directory, `keeps-running-${service}`), ''),
    /** Fail docker ps for the service once it has been held at restart=no, as a daemon that stops answering mid-hold. */
    failPsAfterHold: (service: string) => writeFileSync(join(directory, `ps-fails-after-hold-${service}`), ''),
    /** Fail docker ps for the service once another slot starts, as a daemon that stops answering mid-boot. */
    failPsAfterUp: (service: string) => writeFileSync(join(directory, `ps-fails-after-up-${service}`), ''),
    /** Have a running service exit while it is held, so Docker schedules a restart under the policy restart=no replaces. */
    restartsDuringHold: (service: string) => writeFileSync(join(directory, `restarts-during-hold-${service}`), ''),
    /** Fail the next docker start of the named service. */
    failStartOnce: (service: string) => writeFileSync(join(directory, `start-fails-once-${service}`), ''),
    /** List the container as restarting: a status=running-only probe misses it, and its pending restart fires unless it is stopped. */
    restarting: (service: string) => writeFileSync(join(directory, `restarting-${service}`), ''),
    /** Leave the container listed running after stop and rm both return 0. */
    stayRunning: (service: string) => writeFileSync(join(directory, `stay-running-${service}`), ''),
    /** Configure the docker stub to fail only compose rm on a specific service container. */
    failRm: (service: string) => writeFileSync(join(directory, `rm-fails-${service}`), ''),
    /** Return true when a stopped container record still exists for the service. */
    hasStoppedContainer: (service: string) => existsSync(join(containers, `${service}.stopped`)),
    /** Fail nft redirect updates targeting a specific port. */
    failNftPort: (port: string) => writeFileSync(join(directory, `nft-fail-on-port-${port}`), ''),
    /** Fail the next mv into config/<name>, or into an absolute path, to exercise partial-commit rollback. */
    failMv: (name: string) => writeFileSync(join(directory, 'fail-mv-target'), name),
    directory,
    bin,
    config,
    dataDir,
    /** Fail docker pull attempts to simulate an unreachable registry. */
    registryDown: () => writeFileSync(join(directory, 'registry-down'), ''),
    /** Fail docker compose up when starting the given image digest. */
    upErrors: (image: string) => writeFileSync(join(directory, 'up-errors'), `${image}\n`),
    /** Fail the first docker compose up for the given image, then recover. */
    exitOnce: (image: string) => writeFileSync(join(directory, 'exits-once'), `${image}\n`),
    /** Seed stale images and configure a disk image count cap for pull tests. */
    fillDisk: (stale: number) => {
      const old = Array.from({length: stale}, (_, i) => `${REGISTRY}/zero@sha256:${String(i + 1).repeat(64)}`);
      writeFileSync(join(directory, 'images'), [OLD, ...old].map(image => `${image}\n`).join(''));
      writeFileSync(join(directory, 'disk-images'), String(stale + 1));
    },
    /** Return image digests currently held in the stub store. */
    images: () => read('images').split('\n').filter(Boolean),
    /** Return ordered side-effect steps recorded by the stubs. */
    order: () => read('order').split('\n').filter(Boolean),
    /** Fail docker image prune attempts in the stub. */
    breakPrune: () => writeFileSync(join(directory, 'prune-fails'), ''),
    /** Delete this temporary stub VM directory tree. */
    clean: () => {
      rmSync(directory, {recursive: true, force: true});
    },
  };
}

/** Compose pull/up/logs/stop calls in order as "verb digest". */
export function composed(calls: string): string[] {
  return [...calls.matchAll(/^compose .*? (pull|up|logs|stop|rm)\b.* \| \S+@sha256:(\w)/gm)].map(
    /** One call as "verb digest". */ call => `${call[1]} ${call[2]}`);
}


/** Probe non-blocking exclusive lock acquisition on the shared swap lock file. */
export function trySwapLock(lockFile: string): number | null {
  return spawnSync('python3', [
    '-c', 'import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)',
    lockFile,
  ]).status;
}

/** Wait until stdout contains marker, or reject when the child exits first. */
export function waitStdoutHook(proc: ReturnType<typeof spawn>, marker: string): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    let settled = false;
    let out = '';
    let err = '';
    /** Detach capture listeners and keep pipes draining once settled. */
    const cleanup = () => {
      proc.stdout?.off('data', onStdout);
      proc.stderr?.off('data', onStderr);
      proc.off('close', onClose);
      proc.stdout?.resume();
      proc.stderr?.resume();
    };
    /** Resolve once accumulated stdout includes marker. */
    const onStdout = (chunk: Buffer | string) => {
      if (settled) return;
      out += chunk.toString();
      if (out.includes(marker)) {
        settled = true;
        cleanup();
        resolve();
      }
    };
    /** Capture child stderr for failure diagnostics. */
    const onStderr = (chunk: Buffer | string) => {
      if (!settled) err += chunk.toString();
    };
    /** Reject if child exits before emitting marker. */
    const onClose = (code: number | null) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error(`process exited (${code}) before ${marker}: ${err}`));
    };
    proc.stdout?.on('data', onStdout);
    proc.stderr?.on('data', onStderr);
    proc.on('close', onClose);
  });
}

