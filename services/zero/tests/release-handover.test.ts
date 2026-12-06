import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync} from 'node:fs';
import {homedir} from 'node:os';
import {join} from 'node:path';
import test, {type TestContext} from 'node:test';
import {parse as parseYaml} from 'yaml';
import {LIN, NEW, OLD, REGISTRY, THIRD, composed, hookTimeoutMs, isRunning, script, spawnScript, startScript, trySwapLock, unblockFifo, vm, waitStdoutHook} from './release-helpers.ts';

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
      'test "$(umask)" = 0022',
    ].join('\n');
    for (const file of [script, startScript]) {
      const res = spawnSync('bash', ['-c', probe, 'call', file], {encoding: 'utf8'});
      assert.equal(res.status, 0, `${file}\n${res.stderr}`);
    }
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

test('compose.yaml resolves both blue and green services cleanly with distinct ports, healthchecks, and shared Litestream',
  /** Parse compose YAML anchors/merges via yaml and assert resolved slot service definitions. */
  () => {
  const compose = readFileSync(new URL('../../../infra/zero/compose.yaml', import.meta.url), 'utf8');
  const parsed = parseYaml(compose, {merge: true}) as {services: Record<string, Record<string, unknown>>};
  const services = parsed.services;
  const blue = services['zero-blue'];
  const green = services['zero-green'];
  assert.ok(blue && green, 'both zero-blue and zero-green services must be defined');
  for (const [name, svc, expected] of [
    ['zero-blue', blue, {port: '14848', cs: '14849', ls: '14850', query: '14870', replica: '/data/blue/replica.db'}],
    ['zero-green', green, {port: '24848', cs: '24849', ls: '24850', query: '24870', replica: '/data/green/replica.db'}],
  ] as const) {
    assert.equal(svc.network_mode, 'host', `${name} must use host network`);
    assert.equal(svc.user, '1000:1000', `${name} must run as uid 1000`);
    assert.equal(svc.read_only, true, `${name} must keep read-only rootfs`);
    assert.equal(svc.env_file, '/etc/ge-zero/zero.env', `${name} must read operator env`);
    assert.deepEqual(svc.volumes, ['/var/lib/ge-zero:/data'], `${name} must mount /var/lib/ge-zero:/data`);
    const hc = svc.healthcheck as {test: string[]} | undefined;
    assert.ok(hc?.test?.some(part => part.includes('process.env.ZERO_PORT')), `${name} healthcheck must target ZERO_PORT`);
    assert.equal(hc?.test?.some(part => part.includes('127.0.0.1:4848')), false, `${name} healthcheck must not hardcode 4848`);
    const env = svc.environment as Record<string, unknown>;
    assert.equal(String(env.ZERO_PORT), expected.port);
    assert.equal(String(env.ZERO_CHANGE_STREAMER_PORT), expected.cs);
    assert.equal(String(env.ZERO_LITESTREAM_PORT), expected.ls);
    assert.equal(String(env.GE_ZERO_QUERY_PORT), expected.query);
    assert.equal(env.ZERO_REPLICA_FILE, expected.replica);
    assert.equal(env.ZERO_LITESTREAM_BACKUP_URL, 'file:///data/litestream/');
    assert.equal(env.ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS, undefined);
  }
});

test('an executed poll with no zero.env returns before the swap',
  /** Verify executing the file reaches apply_once, which returns before the lock, prune, mv, and flock. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    zero.withoutBootstrap();
    const started = performance.now();
    const result = spawnScript(['-x', script, '--once'], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stderr, /\bapply_once\b/);
    assert.equal(zero.nftPort(), '');
    assert.equal(zero.calls(), '');
    assert.ok(performance.now() - started < 1000);
  });

test('a healthy swap prunes old Litestream lineages, keeping active and just-retired ones',
  /** Verify prune_lineages removes superseded backups while retaining active and previous ones. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    zero.seedLineage(LIN.oldest);
    zero.seedLineage(LIN.prev);
    zero.seedLineage(LIN.active);
    zero.seedLineage(LIN.green);
    writeFileSync(join(zero.config, 'active-lineage'), `${LIN.green}\n`);
    writeFileSync(join(zero.config, 'previous-lineage'), `${LIN.active}\n`);
    const result = zero.call('prune_lineages', LIN.green);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.dataExists(`litestream/${LIN.green}`), true);
    assert.equal(zero.dataExists(`litestream/${LIN.active}`), true);
    assert.equal(zero.dataExists(`litestream/${LIN.prev}`), false);
    assert.equal(zero.dataExists(`litestream/${LIN.oldest}`), false);
  });

test('a failed Litestream lineage prune is logged and never fails the swap',
  /** Verify lineage prune permission errors log and still return success. */
  t => {
    const zero = vm(undefined);
    t.after(() => {
      zero.unlockLineage(LIN.oldest);
      zero.clean();
    });
    zero.seedLineage(LIN.oldest);
    zero.seedLineage(LIN.prev);
    zero.seedLineage(LIN.active);
    zero.seedLineage(LIN.green);
    writeFileSync(join(zero.config, 'active-lineage'), `${LIN.green}\n`);
    writeFileSync(join(zero.config, 'previous-lineage'), `${LIN.active}\n`);
    zero.lockLineage(LIN.oldest);
    const result = zero.call('prune_lineages', LIN.green);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.dataExists(`litestream/${LIN.oldest}`), true);
    assert.equal(zero.dataExists(`litestream/${LIN.prev}`), false);
    assert.equal(zero.dataExists(`litestream/${LIN.green}`), true);
    assert.match(result.stderr, /litestream lineage prune failed/);
  });

test('a release with commit and no attempt does not shift commit into attempt',
  /** Verify apply_once keeps an omitted attempt empty instead of copying the commit. */
  t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  const result = zero.call('apply_once');
  assert.equal(result.status, 0, result.stderr);
  assert.match(zero.reports(), new RegExp(`running ${REGISTRY}/zero@sha256:a{64}`));
  assert.doesNotMatch(zero.reports(), /attempt/);
});

test('a state commit failure after nft redirect restores the old redirect and tears down standby',
  /** Verify a failed state rename rolls redirect back and removes standby. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.failMv('pending-retire');
  assert.equal(zero.locked().status, 0);
  assert.equal(zero.nftPort(), '14848');
  assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  assert.equal(zero.dataExists('green'), false);
  assert.doesNotMatch(zero.reports(), /running /);
});

test('a failed standby does not delete a new lineage created by the running slot',
  /** Verify failed standby startup leaves concurrent active lineage backups intact. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.seedLineage(LIN.active, true);
  zero.nextLineage(LIN.rotated);
  assert.equal(zero.locked().status, 0);
  assert.equal(zero.dataExists(`litestream/${LIN.rotated}`), true);
});

test('a swap creating zero new lineages skips pruning rather than guessing',
  /** Verify prune_lineages deletes nothing when the recorded new lineage is unknown. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.seedLineage(LIN.prev);
  zero.seedLineage(LIN.active, true);
  writeFileSync(join(zero.config, 'active-lineage'), 'unknown\n');
  const result = zero.call('prune_lineages', 'unknown');
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.dataExists(`litestream/${LIN.prev}`), true);
  assert.equal(zero.dataExists(`litestream/${LIN.active}`), true);
});

const OLDEST = '1796346813271';
const SOURCE = '1796433806891';
const BACKUP = '1796434255136';
const RESTARTED = '1796434999999';

/** zero-cache's message for the copy a standby restores from. */
const restoring = (lineage: string) => `restoring replica from file:///data/litestream/${lineage} (ge_display_0_a@1F2/24B15FA0)`;

/** zero-cache's message for the copy it writes. */
const settingUp = (lineage: string) => `setting up backup to file:///data/litestream/${lineage}`;

/** Which of the three copies are still on disk, oldest first. */
const kept = (zero: ReturnType<typeof vm>) => [OLDEST, SOURCE, BACKUP]
  .map(/** Whether its folder is there. */ id => zero.dataExists(`litestream/${id}`));

/** A VM whose lineage files are lost, with one old copy; the next start adds the source and backup folders. */
function twoNewFolders(t: {after: (clean: () => void) => void}) {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.seedLineage(OLDEST);
  writeFileSync(join(zero.config, 'active-lineage'), 'unknown\n');
  zero.nextLineage(SOURCE, BACKUP);
  return zero;
}

test('two new folders record the pair Zero logs',
  /** Verify both names come from the standby's log, even when the state files read unknown. */
  t => {
    const zero = twoNewFolders(t);
    zero.logMessages('zero-green', restoring(SOURCE), settingUp(BACKUP));
    const result = zero.locked();
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual([zero.lineage('active'), zero.lineage('previous')], [BACKUP, SOURCE]);
    assert.equal(result.stderr.includes('prune skipped'), false);
  });

test('a restarted standby keeps the copy it first forked from',
  /** Verify a copy the standby wrote itself is never taken as the rollback copy. */
  t => {
    const zero = twoNewFolders(t);
    zero.nextLineage(SOURCE, BACKUP, RESTARTED);
    zero.logMessages('zero-green', restoring(SOURCE), settingUp(BACKUP), restoring(BACKUP), settingUp(RESTARTED));
    assert.equal(zero.locked().status, 0);
    assert.deepEqual([zero.lineage('active'), zero.lineage('previous')], [RESTARTED, SOURCE]);
    assert.equal(zero.dataExists(`litestream/${RESTARTED}`), true);
  });

test('prune keeps the fork source and drops the backup a restart replaced',
  /** Verify prune_lineages keeps the recorded source and the copy the standby now writes. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    for (const id of [OLDEST, SOURCE, BACKUP, RESTARTED]) zero.seedLineage(id);
    writeFileSync(join(zero.config, 'active-lineage'), `${RESTARTED}\n`);
    writeFileSync(join(zero.config, 'previous-lineage'), `${SOURCE}\n`);
    const result = zero.call('prune_lineages', RESTARTED);
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(kept(zero), [false, true, false]);
    assert.equal(zero.dataExists(`litestream/${RESTARTED}`), true);
  });

test('a logged backup with no folder is not replaced by another new folder',
  /** Verify the folder count is not trusted when the log names a different backup. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage(OLDEST, true);
    zero.seedLineage(BACKUP);
    zero.logMessages('zero-green', settingUp(RESTARTED));
    const result = spawnScript(['-c', [
      'source "$GE_ZERO_RELEASE_BIN"',
      'set -uo pipefail',
      'umask 077',
      'name_lineages green "$1" "$2" unknown',
      'printf "%s\\n" "$verified_new_lineage"',
    ].join('\n'), 'call', NEW, OLD], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stdout.trim(), 'unknown');
  });

/** A green VM whose swap crashed before retiring blue, with an extra copy a prune could delete. */
function deferredPrune(t: TestContext) {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'green');
  t.after(zero.clean);
  writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${NEW}\n`);
  writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
  for (const id of [OLDEST, SOURCE, BACKUP, RESTARTED]) zero.seedLineage(id);
  writeFileSync(join(zero.config, 'previous-lineage'), `${SOURCE}\n`);
  writeFileSync(join(zero.config, 'active-lineage'), `${BACKUP}\n`);
  writeFileSync(join(zero.config, 'pending-retire'), `green|blue|${OLD}|${BACKUP}\n`);
  return zero;
}

test('a deferred prune spares the copy a restarted Zero now writes',
  /** Verify a later poll keeps a restarted Zero's new copy and still deletes older ones. */
  t => {
    const zero = deferredPrune(t);
    const result = zero.call('prune_lineages', BACKUP);
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.dataExists(`litestream/${RESTARTED}`), true);
    assert.deepEqual(kept(zero), [false, true, true]);
  });

test('a prune never deletes a folder whose name is not a number',
  /** Verify a folder Zero did not name is left where it is. */
  t => {
    const zero = deferredPrune(t);
    zero.seedLineage('1796000000001.bak');
    const result = zero.call('prune_lineages', BACKUP);
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual([OLDEST, '1796000000001.bak'].map(id => zero.dataExists(`litestream/${id}`)), [false, true]);
  });

test('a reworded log keeps the new-folder rule and says the prune is skipped',
  /** Verify unreadable names leave unknown recorded, delete nothing, and say so. */
  t => {
    const zero = twoNewFolders(t);
    zero.logMessages('zero-green', `backing up to file:///data/litestream/${BACKUP}`);
    const result = zero.locked();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.lineage('active'), 'unknown');
    assert.equal(zero.dataExists(`litestream/${OLDEST}`), true);
    assert.match(result.stderr, /zero-green log gave no usable backup or restore source lineage; litestream prune skipped this release/);
  });

test('a logged name with no folder is not recorded',
  /** Verify a name is trusted only when its folder exists. */
  t => {
    const zero = twoNewFolders(t);
    zero.logMessages('zero-green', restoring(SOURCE), settingUp('1796999999999'));
    const result = zero.locked();
    assert.equal(zero.lineage('active'), 'unknown');
    assert.equal(zero.dataExists(`litestream/${OLDEST}`), true);
    assert.match(result.stderr, /zero-green log gave no usable backup lineage; litestream prune skipped this release/);
  });

test('crash recovery takes both lineage names from the standby log',
  /** Verify the resumed handover names its copies like a normal swap. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    for (const id of [OLDEST, SOURCE, BACKUP]) zero.seedLineage(id);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    zero.logMessages('zero-green', restoring(SOURCE), settingUp(BACKUP));
    assert.equal(zero.locked().status, 0);
    assert.deepEqual([zero.lineage('active'), zero.lineage('previous')], [BACKUP, SOURCE]);
  });

test('a failed lineage-marker write does not leave active-slot or .env pointing at the torn-down standby',
  /** Verify active-slot and .env remain unchanged if lineage persistence fails. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.config, 'active-lineage.new'));
    zero.nextLineage(LIN.green);
    assert.equal(zero.locked().status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.doesNotMatch(zero.reports(), /running .*zero@sha256:b/);
  });

test('kill after nft redirect leaves standby serving while active-slot still names blue',
  /** Verify a kill right after nft redirect leaves standby serving on the next restart. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAtNft();
    zero.locked();
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.nftPort(), '24848');
    // Green took the change log, so blue exited and stays down at restart=no (STA-477).
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.restartPolicy('zero-blue'), 'no');
  });

test('crash recovery after nft redirect preserves the serving standby and commits its slot',
  /** Verify recovery commits the standby that is already serving and does not stop it. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const resumed = zero.locked();
    assert.equal(resumed.status, 0, resumed.stderr);
    assert.equal(zero.order().includes('stop:zero-green'), false);
    assert.equal(zero.order().includes('rm:zero-green'), false);
    assert.equal(composed(zero.calls()).includes('up b'), false);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.equal(zero.nftPort(), '24848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD, 'zero-green': NEW});
  });

test('teardown_slot keeps slot data and logs when the container cannot be stopped',
  /** Verify teardown_slot preserves replica data when Docker stop and rm fail. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.breakTeardown('zero-blue');
    const result = zero.call('teardown_slot', 'blue', OLD, NEW);
    assert.notEqual(result.status, 0);
    assert.equal(zero.dataExists('blue/replica.db'), true);
    assert.match(result.stderr, /could not stop zero-blue/);
  });

test('teardown_slot keeps slot data when stop and rm succeed but the container is still running',
  /** Verify a container still listed running is kept after stop and rm return 0. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.stayRunning('zero-blue');
    const result = zero.call('teardown_slot', 'blue', OLD, NEW);
    assert.equal(result.status, 1);
    assert.equal(zero.dataExists('blue/replica.db'), true);
    assert.match(result.stderr, /could not stop zero-blue/);
    assert.deepEqual(zero.order(), ['stop:zero-blue', 'rm:zero-blue']);
    assert.equal(zero.runningContainers()['zero-blue'], OLD);
  });

test('a release poll without stub functions cannot reach the host docker or nft', {timeout: hookTimeoutMs},
  /** Verify a lost curl, docker, or nft function fails closed instead of calling the host binary. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const env = zero.spawnEnv();
    delete env['BASH_FUNC_curl%%'];
    delete env['BASH_FUNC_docker%%'];
    delete env['BASH_FUNC_nft%%'];
    const which = spawnScript(['-c', 'command -v docker || echo NO_DOCKER; command -v nft || echo NO_NFT; command -v curl || echo NO_CURL'],
      env);
    assert.match(which.stdout, /NO_DOCKER/);
    assert.match(which.stdout, /NO_NFT/);
    assert.match(which.stdout, /NO_CURL/);
    const res = spawnScript(['-c', 'source "$GE_ZERO_RELEASE_BIN"; set -uo pipefail; umask 077; apply_once'], env);
    assert.match(res.stderr ?? '', /command not found/);
    assert.equal(zero.nftPort(), '');
    assert.equal(zero.calls(), '');
  });

test('the release poller holds the swap lock while the standby container starts', {timeout: hookTimeoutMs},
  /** Verify apply_once holds the swap lock during standby up and releases it on return. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    writeFileSync(join(zero.directory, 'probe-swap-lock'), lockFile);
    const result = zero.call('apply_once');
    assert.equal(result.status, 0, result.stderr);
    assert.equal(readFileSync(join(zero.directory, 'probe-swap-lock-status'), 'utf8').trim(), '1');
    assert.equal(trySwapLock(lockFile), 0, 'lock must be released when apply_once returns');
  });

test('acquire_lock holds the swap lock through python when flock is off PATH', {timeout: hookTimeoutMs},
  /** Verify the python fallback keeps the lock while the holder is blocked. */
  async t => {
    const zero = vm(undefined);
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    const hold = join(zero.directory, 'hold-gate');
    assert.equal(spawnSync('mkfifo', [hold]).status, 0);
    let holder: ReturnType<typeof spawn> | undefined;
    t.after(() => {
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

// Review (2026-12-05), shown invalid: the handover cases stay in this one file.
// They share the VM harness, and a 1000-line split is a cap with no incident.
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
    t.after(() => {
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
      const res = spawnScript(['-c', 'source "$GE_ZERO_RELEASE_BIN"; set -uo pipefail; umask 077; ensure_slot_dir "$1"', 'call', join(dataDir, 'litestream')],
        {...tools.spawnEnv(), GE_ZERO_MOCK_SLOT_DIR: '', GE_ZERO_CONFIG_DIR: join(dir, 'config'), GE_ZERO_DATA_DIR: dataDir});
      assert.notEqual(res.status, 0, 'symlink target must be rejected');
      assert.match(res.stderr, /symlink|outside/);
    } finally {
      tools.clean();
      rmSync(dir, {recursive: true, force: true});
    }
  });

test('interrupted swap after write_slot_state records pending-retire for next poll cleanup',
  /** Verify a kill during retire leaves the pending-retire marker write_slot_state recorded. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAt('stop');
    zero.call('apply_locked', NEW, `${NEW} ${'c'.repeat(40)}`, `running ${NEW}`, 'tok', REGISTRY);
    assert.equal(existsSync(join(zero.directory, 'kill-on')), false);
    assert.equal(zero.activeSlot(), 'green');
    // Blue already exited at the handover; the next poll's retire removes its stopped container.
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(existsSync(join(zero.directory, 'containers', 'zero-blue.stopped')), true);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), true);
  });

test('pending-retire marker reconciles orphaned old slot on the next steady-state poll',
  /** Verify pending-retire marker retires the old container and cleans its data dir on restart. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'green');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${NEW}\n`);
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'containers', 'zero-blue'), `${OLD}\n`);
    mkdirSync(join(zero.dataDir, 'blue'), {recursive: true});
    writeFileSync(join(zero.config, 'pending-retire'), `green|blue|${OLD}|\n`);
    const resumed = zero.locked();
    assert.equal(resumed.status, 0, resumed.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.dataExists('blue'), false);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
  });

test('stale pending-retire from an uncommitted handover does not retire active slot on rollback',
  /** Verify pending-retire targeting another slot never retires the currently active slot. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    writeFileSync(join(zero.config, 'pending-retire'), `green|blue|${OLD}|\n`);
    const res = zero.locked();
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.dataExists('blue/replica.db'), true);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
  });

test('crash recovery marks active-lineage unknown when prior backup lineage is indeterminate',
  /** Verify recovery after nft redirect marks active-lineage unknown rather than keeping stale pointer. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage(LIN.active, true);
    zero.seedLineage(LIN.green);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    assert.equal(zero.locked().status, 0);
    assert.equal(readFileSync(join(zero.config, 'active-lineage'), 'utf8').trim(), 'unknown');
  });

test('unknown active-lineage prevents pruning of prior slot backups on the next swap',
  /** Verify unknown active-lineage propagates to previous-lineage and skips pruning safely. */
  t => {
    const zero = vm(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}), undefined, 'green');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${NEW}\n`);
    writeFileSync(join(zero.config, 'active-lineage'), 'unknown\n');
    writeFileSync(join(zero.config, 'previous-lineage'), `${LIN.green}\n`);
    zero.seedLineage(LIN.green);
    zero.seedLineage(LIN.blue);
    assert.equal(zero.call('prune_lineages', LIN.blue).status, 0);
    assert.equal(zero.dataExists(`litestream/${LIN.green}`), true);
    assert.equal(zero.dataExists(`litestream/${LIN.blue}`), true);
  });

test('crash recovery rejects an unhealthy standby, restores redirect, and keeps active serving',
  /** Verify running-but-unhealthy standby is not committed as active during crash recovery. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'unhealthy-zero-green'), '');
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const res = zero.locked();
    assert.equal(res.status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.doesNotMatch(zero.reports(), /running .*zero@sha256:b/);
  });

test('prune_lineages skips directory-fd pruning if litestream becomes a symlink',
  /** Verify prune_lineages refuses to traverse a symlink at data/litestream. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    const outside = join(zero.directory, 'outside-target');
    mkdirSync(outside);
    writeFileSync(join(outside, 'keep.txt'), 'safe');
    rmSync(join(zero.dataDir, 'litestream'), {recursive: true});
    assert.equal(spawnSync('ln', ['-s', outside, join(zero.dataDir, 'litestream')]).status, 0);
    writeFileSync(join(zero.config, 'active-lineage'), `${LIN.green}\n`);
    writeFileSync(join(zero.config, 'previous-lineage'), `${LIN.active}\n`);
    const res = zero.call('prune_lineages', LIN.green);
    assert.equal(res.status, 0);
    assert.equal(existsSync(join(outside, 'keep.txt')), true);
    assert.match(res.stderr, /skipping litestream prune on unsafe litestream dir/);
  });

test('ambiguous zero-lineage swap records unknown active-lineage so next swap preserves prior backups',
  /** Verify ambiguous lineage discovery stores unknown rather than retaining a stale pointer. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage(LIN.active, true);
    assert.equal(zero.locked().status, 0);
    assert.equal(readFileSync(join(zero.config, 'active-lineage'), 'utf8').trim(), 'unknown');
  });

test('swap_to_standby keeps standby data when compose ps enumeration fails',
  /** Verify failed standby container lookup aborts swap without deleting live standby replica data. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.dataDir, 'green'), {recursive: true});
    writeFileSync(join(zero.dataDir, 'green', 'replica.db'), 'keep-me');
    zero.failPs('zero-green');
    const res = zero.locked();
    assert.equal(res.status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.dataExists('green/replica.db'), true);
  });

test('redirect rollback failure keeps the serving standby alive instead of causing an outage',
  /** Verify standby is not torn down when state commit and nft rollback both fail. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.config, 'active-lineage.new'));
    zero.nextLineage(LIN.green);
    zero.failNftPort('14848');
    const res = zero.locked();
    assert.equal(res.status, 0);
    assert.equal(zero.nftPort(), '24848');
    // Green holds the change log; restarting blue here would take it back (STA-477).
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.restartPolicy('zero-blue'), 'no');
    assert.match(res.stderr, /redirect rollback failed; keeping serving zero-green/);
  });

test('legacy boot refuses to delete replica files when legacy container stop and rm fail',
  /** Verify start.sh keeps legacy replica files and state untouched if ge-zero-zero-1 stays running. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.breakTeardown('ge-zero-zero-1');
    // Legacy must still be running when start.sh retires it; a held one exits on handover (STA-477).
    zero.keepsRunning('ge-zero-zero-1');
    const res = zero.start();
    assert.notEqual(res.status, 0);
    assert.equal(zero.dataExists('replica.db'), true);
    assert.equal(zero.activeSlot(), 'legacy');
  });

test('failed pre-lock startup secret fetch leaves release staging files intact',
  /** Verify start.sh EXIT trap uses invocation-scoped temp files and never deletes .env.new or active-slot.new. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env.new'), 'RELEASE_STAGED=1\n');
    writeFileSync(join(zero.config, 'active-slot.new'), 'green\n');
    writeFileSync(join(zero.directory, 'curl-fails-access'), '');
    const res = spawnScript([startScript], zero.spawnEnv());
    assert.notEqual(res.status, 0);
    assert.match(readFileSync(join(zero.directory, 'curl-calls'), 'utf8'), /latest:access/);
    assert.equal(readFileSync(join(zero.config, '.env.new'), 'utf8'), 'RELEASE_STAGED=1\n');
    assert.equal(readFileSync(join(zero.config, 'active-slot.new'), 'utf8'), 'green\n');
  });

test('partial state-commit rename failure after .env move restores prior .env, active-slot, and lineages',
  /** Verify restore_state_file rolls back earlier moves when the final active-slot rename fails. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage(LIN.prev);
    writeFileSync(join(zero.config, 'previous-lineage'), `${LIN.prev}\n`);
    zero.seedLineage(LIN.active, true);
    zero.nextLineage(LIN.green);
    zero.failMv('active-slot');
    assert.equal(zero.locked().status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.match(zero.env(), new RegExp(`GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${OLD}`));
    assert.equal(readFileSync(join(zero.config, 'previous-lineage'), 'utf8').trim(), LIN.prev);
    assert.equal(readFileSync(join(zero.config, 'active-lineage'), 'utf8').trim(), LIN.active);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  });

test('failed-image does not suppress crash recovery when port 4848 already targets standby',
  /** Verify apply_locked still recovers a serving standby when the failed-image marker matches. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}));
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const release = `${NEW} ${'c'.repeat(40)} a1`;
    writeFileSync(join(zero.config, 'failed-image'), `${release}\n`);
    const res = zero.call('apply_locked', NEW, release, `running ${NEW} attempt a1`, 'tok', REGISTRY);
    assert.equal(res.status, 0, res.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.equal(zero.runningContainers()['zero-green'], NEW);
    assert.equal(zero.runningContainers()['zero-blue'], undefined);
  });

test('legacy boot leaves ge-zero-zero-1 and replica files intact if blue slot startup fails',
  /** Verify failed blue slot startup aborts legacy migration before retiring ge-zero-zero-1. */
  t => {
    const zero = vm(undefined, OLD, 'legacy');
    t.after(zero.clean);
    zero.upErrors(OLD);
    const res = zero.start();
    assert.notEqual(res.status, 0);
    assert.equal(zero.activeSlot(), 'legacy');
    assert.equal(zero.dataExists('replica.db'), true);
    assert.deepEqual(zero.runningContainers(), {'ge-zero-zero-1': OLD});
  });

test('nftables apply_redirect remains idempotent when table inet ge_zero_redirect already exists',
  /** Verify consecutive nft redirect updates succeed without EEXIST on the second batch. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const first = zero.call('apply_redirect', '24848');
    assert.equal(first.status, 0, first.stderr);
    assert.equal(zero.nftPort(), '24848');
    const second = zero.call('apply_redirect', '14848');
    assert.equal(second.status, 0, second.stderr);
    assert.equal(zero.nftPort(), '14848');
  });

test('rollback to unchanged active image reconciles mismatched nft redirect before reporting',
  /** Verify same-image path restores nft redirect back to active-slot and cleans unreferenced standby. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'rollback'}));
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const res = zero.locked();
    assert.equal(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.match(zero.reports(), /running .*zero@sha256:a.* attempt rollback/);
  });

test('legacy retire failure in start.sh clears redirect and stops untracked blue container',
  /** Verify start.sh does not leave 4848 redirected to untracked zero-blue when --retire-legacy fails. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.breakTeardown('ge-zero-zero-1');
    // Legacy must still be running when start.sh retires it; a held one exits on handover (STA-477).
    zero.keepsRunning('ge-zero-zero-1');
    const res = zero.start();
    assert.notEqual(res.status, 0);
    assert.equal(zero.nftPort(), '');
    assert.deepEqual(zero.runningContainers(), {'ge-zero-zero-1': OLD});
    assert.equal(zero.activeSlot(), 'legacy');
  });

test('interrupted legacy migration with migrated .env and missing active-slot recovers on restart',
  /** Verify start.sh falls back to GE_ZERO_BLUE_IMAGE if .env replaced GE_ZERO_IMAGE before active-slot landed. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${OLD}\n`);
    const res = zero.start();
    assert.equal(res.status, 0, res.stderr);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  });

test('nft stub rejects non-idempotent create table on existing table and delete table on missing table',
  /** Verify test nft stub enforces table existence rules before atomic swaps. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const missingDel = spawnScript(['-c', 'nft -f -'], zero.spawnEnv(), {input: 'delete table inet ge_zero_redirect\n'});
    assert.notEqual(missingDel.status, 0);
    assert.equal(zero.locked().status, 0);
    const duplicateCreate = spawnScript(['-c', 'nft -f -'], zero.spawnEnv(), {input: 'create table inet ge_zero_redirect\n'});
    assert.notEqual(duplicateCreate.status, 0);
  });

test('teardown_slot returns failure when compose rm fails and pending-retire tries once without looping',
  /** Verify one reconcile retires a pending slot once, then a later poll does not retry it. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'green');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${NEW}\n`);
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'containers', 'zero-blue'), `${OLD}\n`);
    writeFileSync(join(zero.config, 'pending-retire'), `green|blue|${OLD}|\n`);
    zero.failRm('zero-blue');
    const first = zero.locked();
    assert.equal(first.status, 0, first.stderr);
    assert.equal(zero.hasStoppedContainer('zero-blue'), true);
    assert.match(first.stderr, /deferred retirement of blue failed; clearing pending-retire/);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
    const afterFirst = zero.calls();
    assert.equal(zero.locked().status, 0);
    assert.equal(zero.calls(), afterFirst);
  });

test('same-image poll installs missing nft redirect before reporting active slot running',
  /** Verify apply_locked reconciles a same-image release instead of swapping. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    assert.equal(zero.nftPort(), '');
    const release = `${OLD} ${'c'.repeat(40)}`;
    const res = zero.call('apply_locked', OLD, release, `running ${OLD}`, 'tok', REGISTRY);
    assert.equal(res.status, 0, res.stderr);
    assert.equal(zero.nftPort(), '14848');
    assert.match(zero.reports(), /running .*zero@sha256:a/);
  });

test('same-image legacy poll preserves start.sh blue redirect after .env migration before active-slot lands',
  /** Verify legacy poll recovers active-slot=blue instead of deleting :14848 when GE_ZERO_IMAGE is cleared. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}), undefined, 'legacy');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${OLD}\n`);
    writeFileSync(join(zero.directory, 'containers', 'zero-blue'), `${OLD}\n`);
    rmSync(join(zero.directory, 'containers', 'ge-zero-zero-1'), {force: true});
    writeFileSync(join(zero.directory, 'nft-port'), '14848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :14848 }\n}\n');
    const res = zero.locked();
    assert.equal(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.equal(zero.activeSlot(), 'blue');
  });

test('start.sh keeps serving blue if --retire-legacy errors after ge-zero-zero-1 already stopped',
  /** Verify start.sh does not clear redirect or stop zero-blue when ge-zero-zero-1 is no longer running. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    // Both hold probes must answer: a failed one stops the boot before blue starts (STA-477).
    zero.failPsAfterUp('ge-zero-zero-1');
    const res = zero.start();
    assert.notEqual(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  });

test('start.sh keeps serving blue if --clear-redirect fails while undoing legacy retire failure',
  /** Verify --clear-redirect failure prevents stopping zero-blue behind an active redirect. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.breakTeardown('ge-zero-zero-1');
    // Legacy must still be running when start.sh retires it; a held one exits on handover (STA-477).
    zero.keepsRunning('ge-zero-zero-1');
    writeFileSync(join(zero.directory, 'nft-delete-fails'), '');
    const res = zero.start();
    assert.notEqual(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD, 'ge-zero-zero-1': OLD});
  });

test('start.sh redirects traffic to active slot before stopping standby',
  /** Verify start.sh moves nft 4848 redirect before stopping the other slot. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${OLD}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const ok = zero.start();
    assert.equal(ok.status, 0, ok.stderr);
    const order = zero.order();
    assert.equal(order.indexOf('nft:14848') < order.indexOf('stop:zero-green'), true, JSON.stringify(order));
  });

test('start.sh fails when stopping the standby slot errors',
  /** Verify a standby stop error fails start after the active slot is up. */
  t => {
    const broken = vm(undefined);
    t.after(broken.clean);
    broken.breakTeardown('zero-green');
    const fail = broken.start();
    assert.notEqual(fail.status, 0);
  });

test('legacy first-cutover rolls back nft redirect, standby container, and preserves legacy replica when active-slot mv fails',
  /** Verify state commit rollback from legacy deletes redirect, cleans green, and preserves legacy replica.db. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'legacy');
    t.after(zero.clean);
    zero.failMv('active-slot');
    const res = zero.locked();
    assert.equal(res.status, 0);
    assert.equal(zero.activeSlot(), 'legacy');
    assert.equal(zero.nftPort(), '');
    assert.equal(zero.dataExists('replica.db'), true);
    assert.equal(zero.dataExists('green'), false);
    assert.deepEqual(zero.runningContainers(), {'ge-zero-zero-1': OLD});
    assert.doesNotMatch(zero.reports(), /running /);
  });
