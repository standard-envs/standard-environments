import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, readlinkSync, rmSync, statSync, writeFileSync} from 'node:fs';
import {homedir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {NEW, OLD, THIRD, hookTimeoutMs, isRunning, linkHostTools, runBash, script, spawnScript, startScript, trySwapLock, unblockFifo, vm, waitStdoutHook} from './release-helpers.ts';

/** A FIFO directory under the cache root. System temp is not the test scratch location. */
function fifoDir(): string {
  const root = join(homedir(), '.cache', 'ge-zero-release-tests');
  mkdirSync(root, {recursive: true});
  return mkdtempSync(join(root, 'fifo-'));
}

/** Kill a detached script and the stub subshell in its process group. */
function stopTree(proc: ReturnType<typeof spawn> | undefined): void {
  if (proc?.pid === undefined) return;
  try { process.kill(-proc.pid, 'SIGKILL'); } catch { /* the child already exited */ }
}

test('sourcing the release scripts leaves the caller shell options and umask',
  /** Verify source defines functions without changing the caller set options or umask. */
  () => {
    const probe = [
      'set +e +u +o pipefail',
      'umask 022',
      'before=$(set +o)',
      'source "$1"',
      'after=$(set +o)',
      'test "$before" = "$after"',
      'options=$?',
      'test "$(umask)" = 0022',
      'mask=$?',
      'test "$options" = 0 && test "$mask" = 0',
    ].join('\n');
    for (const file of [script, startScript]) {
      const res = spawnSync('bash', ['-c', probe, 'call', file], {encoding: 'utf8'});
      assert.equal(res.status, 0, `${file}\n${res.stderr}`);
    }
  });

test('a direct poll sets nounset, pipefail, and umask 077', {timeout: hookTimeoutMs},
  /** Verify executing the poller applies the execute-only set and umask. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const result = runBash(['-x', script, '--once'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stderr, /\+ set -uo pipefail/);
    assert.match(result.stderr, /\+ umask 077/);
    assert.notEqual(zero.calls(), '');
  });

test('fifo cleanup reaps the stub subshell before the directory is removed', {timeout: hookTimeoutMs},
  /** Verify a process-group kill ends the subshell that read is blocked in. */
  async () => {
    const dir = fifoDir();
    assert.ok(dir.startsWith(join(homedir(), '.cache', 'ge-zero-release-tests')));
    const gate = join(dir, 'gate');
    assert.equal(spawnSync('mkfifo', [gate]).status, 0);
    // macOS /bin/bash 3.2 has no $BASHPID; an exec'd sh in a command substitution reports the subshell as its parent.
    const proc = spawn('bash', ['-c', '( echo "$(exec sh -c \'echo $PPID\')"; echo ready; read -r _ <"$1" )', 'call', gate], {detached: true});
    let child = '';
    proc.stdout?.on('data', chunk => { child += chunk.toString(); });
    try {
      await waitStdoutHook(proc, 'ready');
      const childPid = Number(child.split('\n')[0]);
      assert.ok(childPid > 0);
      stopTree(proc);
      await new Promise<void>(resolve => proc.on('close', () => resolve()));
      assert.equal(isRunning(childPid), false);
    } finally {
      stopTree(proc);
      rmSync(dir, {recursive: true, force: true});
    }
  });

test('fifo cleanup returns when no reader has the gate open', {timeout: hookTimeoutMs},
  /** Verify a gate with no reader returns. A blocking open hits the hang bound. */
  () => {
    const dir = fifoDir();
    assert.ok(dir.startsWith(join(homedir(), '.cache', 'ge-zero-release-tests')));
    try {
      const gate = join(dir, 'gate');
      assert.equal(spawnSync('mkfifo', [gate]).status, 0);
      const opened = spawnSync(process.execPath, ['--experimental-strip-types', '--no-warnings', '-e',
        'import {unblockFifo} from "./tests/release-helpers.ts"; unblockFifo(process.argv[1]);', gate],
        {encoding: 'utf8', timeout: hookTimeoutMs});
      assert.equal(opened.status, 0, opened.stderr);
    } finally {
      rmSync(dir, {recursive: true, force: true});
    }
  });

test('acquire_lock holds the swap lock through python when flock is off PATH', {timeout: hookTimeoutMs},
  /** Verify the python fallback keeps the lock while the holder is blocked. */
  async t => {
    const zero = vm(undefined);
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    const hold = join(zero.directory, 'hold-gate');
    assert.equal(spawnSync('mkfifo', [hold]).status, 0);
    let holder: ReturnType<typeof spawn> | undefined;
    t.after(/** Stop the lock holder and unblock its fifo. */ () => {
      stopTree(holder);
      unblockFifo(hold);
    });
    t.after(zero.clean);
    zero.dropFlock();
    const env = zero.spawnEnv();
    holder = spawn('bash', ['-c', [
      'source "$GE_ZERO_RELEASE_BIN"',
      'set -uo pipefail',
      'umask 077',
      'exec 9>"$lock_file"',
      'acquire_lock',
      'echo HELD',
      'read -r _ <"$1"',
    ].join('\n'), 'call', hold], {env, detached: true});
    await waitStdoutHook(holder, 'HELD');
    assert.notEqual(trySwapLock(lockFile), 0, 'python fallback holds the swap lock');
    writeFileSync(hold, 'go\n');
  });

test('start.sh holds the shared swap lock across slot selection through redirect', {timeout: hookTimeoutMs},
  /** Verify start.sh holds the shared lock while starting the active slot before redirect. */
  async t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    let startProc: ReturnType<typeof spawn> | undefined;
    const gate = join(zero.directory, 'up-gate-zero-blue');
    t.after(/** Stop start.sh before the directory goes, so a blocked subshell cannot hold the gate. */ () => {
      stopTree(startProc);
      unblockFifo(gate);
    });
    t.after(zero.clean);
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    assert.equal(spawnSync('mkfifo', [gate]).status, 0);
    const env = zero.spawnEnv();
    startProc = spawn('bash', ['-c', 'source "$1"; set -euo pipefail; umask 077; main', 'call', startScript], {env, detached: true});
    await waitStdoutHook(startProc, 'HOOK_UP_zero-blue');
    assert.notEqual(trySwapLock(lockFile), 0, 'start.sh must hold shared swap lock during slot start and redirect');
    writeFileSync(gate, 'go\n');
    const code = await new Promise<number | null>(resolve => startProc.on('close', c => resolve(c)));
    assert.equal(code, 0);
    assert.equal(trySwapLock(lockFile), 0, 'start.sh must release lock after exit');
  });


test('start.sh and ge-zero-release.sh serialize slot selection, container start, and redirect', {timeout: hookTimeoutMs},
  /** Verify start.sh is blocked in flock before the holder lets go. */
  async t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    zero.installFlockSeam();
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    const hold = join(zero.directory, 'hold-gate');
    const up = join(zero.directory, 'up-gate-zero-blue');
    const flockWait = join(zero.directory, 'flock-wait');
    assert.equal(spawnSync('mkfifo', [hold]).status, 0);
    assert.equal(spawnSync('mkfifo', [up]).status, 0);
    assert.equal(spawnSync('mkfifo', [flockWait]).status, 0);
    writeFileSync(join(zero.directory, 'signal-login'), '');
    let holder: ReturnType<typeof spawn> | undefined;
    let startProc: ReturnType<typeof spawn> | undefined;
    let lockReached: ReturnType<typeof spawn> | undefined;
    t.after(/** Stop the children and unblock their fifos. */ () => {
      stopTree(holder);
      stopTree(startProc);
      stopTree(lockReached);
      unblockFifo(hold);
      unblockFifo(up);
      unblockFifo(flockWait);
    });
    t.after(zero.clean);
    const env = zero.spawnEnv();
    holder = spawn('bash', ['-c', [
      'source "$GE_ZERO_RELEASE_BIN"',
      'set -uo pipefail',
      'umask 077',
      'exec 9>"$lock_file"',
      'acquire_lock',
      'echo HELD',
      'read -r _ <"$1"',
    ].join('\n'), 'call', hold], {env, detached: true});
    await waitStdoutHook(holder, 'HELD');
    assert.notEqual(trySwapLock(lockFile), 0, 'release holds the swap lock');
    lockReached = spawn('bash', ['-c', 'read -r _ <"$1"; echo LOCKED', 'call', flockWait], {env, detached: true});
    startProc = spawn('bash', ['-c', 'source "$1"; set -euo pipefail; umask 077; main', 'call', startScript], {env, detached: true});
    await waitStdoutHook(lockReached, 'LOCKED');
    assert.equal(existsSync(join(zero.directory, 'up-entered-zero-blue')), false);
    assert.notEqual(trySwapLock(lockFile), 0, 'a held lock stays held');
    const started = waitStdoutHook(startProc, 'HOOK_UP_zero-blue');
    writeFileSync(hold, 'go\n');
    await started;
    writeFileSync(up, 'go\n');
    const code = await new Promise<number | null>(resolve => startProc!.on('close', code => resolve(code)));
    assert.equal(code, 0);
    assert.equal(trySwapLock(lockFile), 0);
  });

test('a pass that waited for the swap lock applies the release named after the lock was free', {timeout: hookTimeoutMs},
  /** Verify --once reads zero.json under the lock, so a release changed while it waited is the one it applies. */
  async t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'one'}));
    zero.installFlockSeam();
    const hold = join(zero.directory, 'hold-gate');
    const flockWait = join(zero.directory, 'flock-wait');
    assert.equal(spawnSync('mkfifo', [hold]).status, 0);
    assert.equal(spawnSync('mkfifo', [flockWait]).status, 0);
    let holder: ReturnType<typeof spawn> | undefined;
    let lockReached: ReturnType<typeof spawn> | undefined;
    let once: ReturnType<typeof spawn> | undefined;
    t.after(/** Stop the children and unblock their fifos. */ () => {
      stopTree(holder);
      stopTree(lockReached);
      stopTree(once);
      unblockFifo(hold);
      unblockFifo(flockWait);
    });
    t.after(zero.clean);
    const env = zero.spawnEnv();
    holder = spawn('bash', ['-c', [
      'source "$GE_ZERO_RELEASE_BIN"',
      'set -uo pipefail',
      'exec 9>"$lock_file"',
      'acquire_lock',
      'echo HELD',
      'read -r _ <"$1"',
    ].join('\n'), 'call', hold], {env, detached: true});
    await waitStdoutHook(holder, 'HELD');
    lockReached = spawn('bash', ['-c', 'read -r _ <"$1"; echo LOCKED', 'call', flockWait], {env, detached: true});
    once = spawn('bash', [script, '--once'], {env, detached: true});
    await waitStdoutHook(lockReached, 'LOCKED');
    zero.release(JSON.stringify({image: THIRD, commit: 'c'.repeat(40), attempt: 'two'}));
    writeFileSync(hold, 'go\n');
    const code = await new Promise<number | null>(resolve => once!.on('close', c => resolve(c)));
    assert.equal(code, 0);
    assert.equal(zero.activeImage(), THIRD);
    assert.match(zero.reports(), /attempt two/);
    assert.doesNotMatch(zero.reports(), /attempt one/);
  });

test('ensure_slot_dir creates a slot directory at mode 0755',
  /** Verify the O_NOFOLLOW path forces mode 0755 under a tight umask. */
  () => {
    const root = join(homedir(), '.cache', 'ge-zero-release-tests');
    mkdirSync(root, {recursive: true});
    const dir = mkdtempSync(join(root, 'slot-'));
    const dataDir = join(dir, 'data');
    const config = join(dir, 'config');
    mkdirSync(dataDir);
    mkdirSync(config);
    const tools = vm(undefined);
    try {
      const target = join(dataDir, 'green');
      const res = spawnSync('bash', ['-c', 'source "$GE_ZERO_RELEASE_BIN"; set -uo pipefail; umask 077; ensure_slot_dir "$1"', 'call', target], {
        encoding: 'utf8',
        env: {...tools.spawnEnv(), GE_ZERO_MOCK_SLOT_DIR: '', GE_ZERO_CONFIG_DIR: config, GE_ZERO_DATA_DIR: dataDir},
      });
      assert.equal(res.status, 0, res.stderr);
      assert.equal(statSync(target).mode & 0o777, 0o755);
    } finally {
      tools.clean();
      rmSync(dir, {recursive: true, force: true});
    }
  });

test('ensure_slot_dir rejects symlinks inside writable data_dir before chmod',
  /** Verify container-controlled symlinks cannot redirect root chmod/chown. */
  () => {
    const root = join(homedir(), '.cache', 'ge-zero-release-tests');
    mkdirSync(root, {recursive: true});
    const dir = mkdtempSync(join(root, 'symlink-'));
    assert.ok(dir.startsWith(`${root}/`), dir);
    const dataDir = join(dir, 'data');
    const outside = join(dir, 'outside');
    mkdirSync(dataDir);
    mkdirSync(outside);
    chmodSync(outside, 0o700);
    assert.equal(spawnSync('ln', ['-s', outside, join(dataDir, 'litestream')]).status, 0);
    const tools = vm(undefined);
    try {
      const res = spawnSync('bash', ['-c', 'source "$GE_ZERO_RELEASE_BIN"; set -uo pipefail; umask 077; ensure_slot_dir "$1"', 'call', join(dataDir, 'litestream')], {
        encoding: 'utf8',
        env: {...tools.spawnEnv(), GE_ZERO_MOCK_SLOT_DIR: '', GE_ZERO_CONFIG_DIR: join(dir, 'config'), GE_ZERO_DATA_DIR: dataDir},
      });
      assert.notEqual(res.status, 0, 'symlink target must be rejected');
      assert.match(res.stderr, /symlink|outside/);
    } finally {
      tools.clean();
      rmSync(dir, {recursive: true, force: true});
    }
  });

test('the agent waits on its subscription until zero.json is written, then acks what came',
  /** Verify an empty pull is asked again, and the pull that brings a message returns 0 after its ack. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'pulls'), '{}\n{"receivedMessages":[{"ackId":"a1","message":{"attributes":{"objectId":"zero.json"}}}]}\n');
    const result = zero.call('wait_for_change');
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.curls().split('\n').filter(call => call.endsWith('/subscriptions/ge-dev-zero-release-changes:pull')).length, 2);
    assert.equal(readFileSync(join(zero.directory, 'acks'), 'utf8').trim(), '{"ackIds":["a1"]}');
  });

test('a pull that runs out its deadline is asked again at once, then acks what came',
  /** Verify a held pull ends at its 120 s deadline and counts as an empty answer, so a stalled connection never holds the agent. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'pulls'), 'TIMEOUT\n{"receivedMessages":[{"ackId":"a1","message":{"attributes":{"objectId":"zero.json"}}}]}\n');
    const result = zero.call('wait_for_change');
    assert.equal(result.status, 0, result.stderr);
    const pulls = zero.curls().split('\n').filter(call => call.endsWith('/subscriptions/ge-dev-zero-release-changes:pull'));
    assert.equal(pulls.length, 2);
    assert.match(pulls[0], /^--max-time 120 /);
    assert.equal(readFileSync(join(zero.directory, 'acks'), 'utf8').trim(), '{"ackIds":["a1"]}');
  });

test('a host whose GNU timeout is named gtimeout still gives the scripts timeout',
  /** Verify Homebrew's gtimeout on macOS is linked as timeout, which the readiness waits run. */
  t => {
    const dir = fifoDir();
    t.after(() => rmSync(dir, {recursive: true, force: true}));
    const host = join(dir, 'host'), bin = join(dir, 'bin');
    mkdirSync(host);
    mkdirSync(bin);
    writeFileSync(join(host, 'gtimeout'), '#!/bin/sh\n', {mode: 0o755});
    const path = process.env.PATH;
    process.env.PATH = host;
    try { linkHostTools(bin); } finally { process.env.PATH = path; }
    assert.equal(readlinkSync(join(bin, 'timeout')), join(host, 'gtimeout'));
  });

/** Simulate host tools without GNU date, in-place sed or base64 flags. */
function restrictHostTools(directory: string): void {
  const bin = join(directory, 'bin');
  for (const [name, check] of [['date', '[ "$1" != +%s.%N ] || { echo 1700000000.N; exit 0; }'],
    ['sed', '[ "$1" != -i ] || exit 2']]) {
    const path = join(bin, name);
    const real = readlinkSync(path);
    rmSync(path);
    writeFileSync(path, `#!/bin/sh\n${check}\nexec '${real}' "$@"\n`, {mode: 0o755});
  }
  const tool = join(bin, 'base64');
  rmSync(tool, {force: true});
  writeFileSync(tool, '#!/bin/sh\nexit 2\n', {mode: 0o755});
}

test('a restricted host consumes successive wakes and timestamps a restart',
  /** Verify each pull removes one batch and Docker gets a fractional timestamp. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    restrictHostTools(zero.directory);
    zero.restarting('zero-blue');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    const pulls = join(zero.directory, 'pulls');
    writeFileSync(pulls, ['a1', 'a2'].map(ackId => JSON.stringify({receivedMessages: [{ackId, message: {}}]})).join('\n') + '\n');
    for (const id of ['a1', 'a2']) {
      const pull = zero.call('wait_for_change');
      assert.equal(pull.status, 0, pull.stderr || id);
    }
    assert.deepEqual({
      cursor: /^events --since \d+\.\d+ --filter container=ge-zero-zero-blue-1 --filter event=start \|/m.test(zero.calls()),
      acks: readFileSync(join(zero.directory, 'acks'), 'utf8').trim().split('\n'),
      remaining: readFileSync(pulls, 'utf8'),
    }, {cursor: true, acks: ['{"ackIds":["a1"]}', '{"ackIds":["a2"]}'], remaining: ''});
  });

test('a Zero report survives a host without GNU base64',
  /** Verify the agent and the harness preserve the image and attempt without GNU flags. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    restrictHostTools(zero.directory);
    const report = `running ${OLD} attempt a1`;
    const result = zero.call('report', report);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.reports(), `--data ${report} vm=zero\n`);
  });

test('the access token reaches curl through a header pipe, never its command line',
  /** Verify the pull, ack, zero.json read and report keep the token out of `ps`, as the main VM agent's header file does. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'pulls'), '{"receivedMessages":[{"ackId":"a1","message":{"attributes":{"objectId":"zero.json"}}}]}\n');
    assert.equal(zero.call('wait_for_change').status, 0);
    const pass = spawnScript([script, '--once'], zero.spawnEnv());
    assert.equal(pass.status, 0, pass.stderr);
    assert.doesNotMatch(zero.curls(), /Bearer/);
    const headers = readFileSync(join(zero.directory, 'curl-headers'), 'utf8').trim().split('\n');
    assert.ok(headers.length >= 4 && headers.every(header => header === 'Authorization: Bearer tok'), headers.join('\n'));
  });

test('a pull that fails returns 1, so the agent waits before asking again',
  /** Verify a failed pull is a failure the loop's retry wait answers, not a wake. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const result = zero.call('wait_for_change');
    assert.equal(result.status, 1);
    assert.equal(existsSync(join(zero.directory, 'acks')), false);
  });

/** Run one pass and print whether it asked for a retry pass. */
function passRetry(zero: ReturnType<typeof vm>): string {
  const result = spawnScript(['-c', 'source "$GE_ZERO_RELEASE_BIN"; set -uo pipefail; umask 077; apply_once; echo "retry=$retry_pass"'],
    zero.spawnEnv());
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim().split('\n').at(-1) ?? '';
}

const release = JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'});
/** One pass's setup, the retry_pass it must leave, and anything else it must leave behind. */
type RetryRow = {name: string; zeroJson?: string; dockerFailsOn?: string; setup?: (zero: ReturnType<typeof vm>) => void;
  retry: 0 | 1; check?: (zero: ReturnType<typeof vm>) => void};
const retryRows: RetryRow[] = [
  {name: 'a swap that succeeded', zeroJson: release, retry: 0, check: zero => assert.equal(zero.activeImage(), NEW)},
  {name: 'nothing released yet (404)', retry: 0},
  {name: 'a zero.json naming no digest', zeroJson: '{"image":"latest"}', retry: 0,
    check: zero => assert.match(zero.reports(), /zero\.json names no zero digest/)},
  {name: 'the running image named again (reconcile)', zeroJson: JSON.stringify({image: OLD, commit: 'c'.repeat(40)}), retry: 0},
  {name: 'a swap that failed with its digest recorded', zeroJson: release, dockerFailsOn: NEW, retry: 0,
    check: zero => assert.equal(existsSync(join(zero.config, 'failed-image')), true)},
  {name: 'zero.json unreadable', zeroJson: release, setup: zero => writeFileSync(join(zero.directory, 'curl-fails'), ''), retry: 1},
  {name: 'no zero.env before ge-zero.service first starts', zeroJson: release, setup: zero => zero.withoutBootstrap(), retry: 1},
  {name: 'the redirect cannot be read', zeroJson: JSON.stringify({image: OLD, commit: 'c'.repeat(40)}),
    setup: zero => zero.failNftList(), retry: 1},
  {name: 'a failed swap that left traffic on the standby', zeroJson: release, retry: 1,
    setup: zero => { zero.failMv('active-slot'); zero.failNftPort('14848'); },
    check: zero => { assert.equal(zero.nftPort(), '24848'); assert.equal(existsSync(join(zero.config, 'failed-image')), false); }},
  {name: 'a standby teardown still owed', zeroJson: release, retry: 1,
    setup: zero => { zero.upErrors(NEW); zero.breakTeardown('zero-green'); }},
  {name: 'an old slot whose retirement failed after the swap', zeroJson: release, retry: 1,
    setup: zero => zero.breakTeardown('zero-blue'),
    check: zero => {
      assert.equal(existsSync(join(zero.config, 'pending-retire')), true);
      rmSync(join(zero.directory, 'stop-fails-zero-blue'));
      assert.equal(passRetry(zero), 'retry=0', 'the retry pass retires the old slot and finishes');
      assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
      assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    }},
  {name: 'a running report whose publish stalled', zeroJson: release, setup: zero => zero.stallReports(), retry: 1},
  {name: 'a running report that did not publish', zeroJson: release, setup: zero => zero.breakReports(), retry: 1,
    check: zero => {
      rmSync(join(zero.directory, 'reports-broken'));
      assert.equal(passRetry(zero), 'retry=0', 'the retry pass reports again and finishes');
      assert.match(zero.reports(), new RegExp(`running ${NEW} attempt a1 vm=zero`));
    }},
];

for (const row of retryRows) {
  test(`a pass runs again unless it reached a finished outcome: ${row.name}`,
    /** Verify a finished outcome clears retry_pass and any other outcome leaves the default retry armed. */
    t => {
      const zero = vm(row.zeroJson, row.dockerFailsOn);
      t.after(zero.clean);
      row.setup?.(zero);
      assert.equal(passRetry(zero), `retry=${row.retry}`, row.name);
      row.check?.(zero);
    });
}

test('a slot that is restarting is followed into its next start before its log is read',
  /** Verify --wait-ready waits for Docker's start event, then finds the listening line. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.restarting('zero-blue');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.match(zero.calls(), /^events --since \d+\.\d+ --filter container=ge-zero-zero-blue-1 --filter event=start \|/m);
    assert.match(zero.calls(), /^logs --follow --since 2026-12-17T10:00:00\.\d{9}Z ge-zero-zero-blue-1 \|/m);
  });

test('a slot followed into its next start reads its log only for what is left of one readiness deadline',
  /** Verify the start-event wait and the log wait share GE_ZERO_READY_SECONDS rather than each taking all of it. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.restarting('zero-blue');
    const bin = join(zero.directory, 'bin');
    const realDate = readlinkSync(join(bin, 'date'));
    const realTimeout = readlinkSync(join(bin, 'timeout'));
    rmSync(join(bin, 'date'));
    rmSync(join(bin, 'timeout'));
    // `date +%s` moves 500 s on each later call, as if the start took that long; `timeout` records each deadline.
    writeFileSync(join(bin, 'date'), `#!/bin/bash
if [ "$*" = +%s ]; then
  n=$(cat "$TEST_STATE/date-calls" 2>/dev/null || echo 0); echo $((n + 1)) >"$TEST_STATE/date-calls"
  echo $((1000000 + n * 500)); exit 0
fi
exec '${realDate}' "$@"
`, {mode: 0o755});
    writeFileSync(join(bin, 'timeout'), `#!/bin/bash\necho "$1" >>"$TEST_STATE/timeouts"\nexec '${realTimeout}' "$@"\n`, {mode: 0o755});
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(readFileSync(join(zero.directory, 'timeouts'), 'utf8').trim().split('\n'), ['600', '100']);
  });

test('a running slot that answers /keepalive is ready without reading its log',
  /** Verify --wait-ready takes a listening slot's own answer, whose log may have dropped its line (a boot empties /run). */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'unhealthy-zero-blue'), '');
    writeFileSync(join(zero.directory, 'listening-14848'), '');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.match(zero.curls(), /http:\/\/127\.0\.0\.1:14848\/keepalive$/m);
    assert.doesNotMatch(zero.calls(), /^logs --follow/m);
  });

test('a slot that stopped accepting is not ready on the listening line it logged before',
  /** Verify a slot whose /keepalive fails is not ready on its start's stale line, as the read after that line fails too. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'drained-zero-blue'), '');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 1, result.stderr);
    assert.match(zero.calls(), /^logs --follow --since 2026-12-17T10:00:00\.\d{9}Z ge-zero-zero-blue-1 \|/m);
    assert.equal(zero.curls().match(/:14848\/keepalive$/gm)?.length, 2);
  });

test('a slot that logged it listens before a failed read is ready once a read answers',
  /** Verify the log is followed from the slot's start, so a line logged before a transient /keepalive failure counts. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'listened-early-zero-blue'), '');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.curls().match(/:14848\/keepalive$/gm)?.length, 2);
  });

test('a slot that logs it listens and drains during that read is not ready',
  /** Verify a listening line counts only when one more /keepalive read answers after it (zero-cache's SelfDrain fails it). */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'drains-zero-blue'), '');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 1, result.stderr);
    assert.equal(zero.curls().match(/:14848\/keepalive$/gm)?.length, 2);
  });

test('a slot that never gets ready leaves its log in the journal for start.sh',
  /** Verify a failed --wait-ready writes the slot's container log to stderr, as `up --wait` once wrote compose's error. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'unhealthy-zero-blue'), '');
    writeFileSync(join(zero.directory, 'log-zero-blue'), 'zero-cache: replica lineage mismatch\n');
    const result = spawnScript([script, '--wait-ready', 'blue'], zero.spawnEnv());
    assert.equal(result.status, 1);
    assert.match(result.stderr, /ge-zero-release: zero-blue is not ready; log of ge-zero-zero-blue-1:\nzero-cache: replica lineage mismatch$/m);
  });

test('a slot Docker does not start again, or whose zero-cache never says it listens, is not ready',
  /** Verify --wait-ready fails without reading a dead run's log, and fails when the line never comes. */
  t => {
    const stopped = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(stopped.clean);
    stopped.restarting('zero-blue');
    writeFileSync(join(stopped.directory, 'never-starts-zero-blue'), '');
    assert.equal(spawnScript([script, '--wait-ready', 'blue'], stopped.spawnEnv()).status, 1);
    assert.doesNotMatch(stopped.calls(), /^logs --follow/m);
    const silent = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(silent.clean);
    writeFileSync(join(silent.directory, 'unhealthy-zero-blue'), '');
    assert.equal(spawnScript([script, '--wait-ready', 'blue'], silent.spawnEnv()).status, 1);
  });
