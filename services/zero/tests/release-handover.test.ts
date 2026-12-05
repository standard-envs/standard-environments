import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test, {type TestContext} from 'node:test';
import {parse as parseYaml} from 'yaml';
import {NEW, OLD, REGISTRY, THIRD, composed, script, trySwapLock, vm, waitStdoutHook} from './release-helpers.ts';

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

test('a healthy swap prunes old Litestream lineages, keeping active and just-retired ones',
  /** Verify prune_lineages removes superseded backups while retaining active and previous ones. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.seedLineage('lin-oldest');
  zero.seedLineage('lin-prev');
  zero.seedLineage('lin-active-blue', true);
  zero.nextLineage('lin-new-green');
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.dataExists('litestream/lin-new-green'), true);
  assert.equal(zero.dataExists('litestream/lin-active-blue'), true);
  assert.equal(zero.dataExists('litestream/lin-prev'), false);
  assert.equal(zero.dataExists('litestream/lin-oldest'), false);
});

test('a failed Litestream lineage prune is logged and never fails the swap',
  /** Verify lineage prune permission errors log cleanly without failing handover. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(() => {
    zero.unlockLineage('lin-locked');
    zero.clean();
  });
  zero.seedLineage('lin-locked');
  zero.lockLineage('lin-locked');
  zero.seedLineage('lin-active-blue', true);
  zero.nextLineage('lin-new-green');
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.activeSlot(), 'green');
  assert.match(zero.reports(), /--data running .*zero@sha256:b{64}\s+http:/m);
  assert.match(result.stderr, /litestream lineage prune failed/);
});

test('a release with commit and no attempt does not shift commit into attempt',
  /** Verify omitted attempt stays empty rather than inheriting the commit SHA. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.match(zero.reports(), new RegExp(`--data running ${REGISTRY}/zero@sha256:b{64}\\s+http:`, 'm'));
  assert.doesNotMatch(zero.reports(), /attempt/);
});

test('a state commit failure after nft redirect restores the old redirect and tears down standby',
  /** Verify read-only config state failure rolls redirect back and removes standby. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(() => {
    zero.unlockConfig();
    zero.clean();
  });
  zero.lockConfig();
  assert.equal(zero.run().status, 0);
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
  zero.seedLineage('lin-active-blue', true);
  zero.nextLineage('lin-rotated-by-active');
  assert.equal(zero.run().status, 0);
  assert.equal(zero.dataExists('litestream/lin-rotated-by-active'), true);
});

test('a swap creating zero new lineages skips pruning rather than guessing',
  /** Verify ambiguous zero-lineage swaps skip lineage pruning safely. */
  t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.seedLineage('lin-prev');
  zero.seedLineage('lin-active-blue', true);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.dataExists('litestream/lin-prev'), true);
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

test('two new folders record the pair Zero logs and prune the rest',
  /** Verify both names come from the standby's log, even when the state files read unknown. */
  t => {
    const zero = twoNewFolders(t);
    zero.logMessages('zero-green', restoring(SOURCE), settingUp(BACKUP));
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual([zero.lineage('active'), zero.lineage('previous')], [BACKUP, SOURCE]);
    assert.deepEqual(kept(zero), [false, true, true]);
    assert.equal(result.stderr.includes('prune skipped'), false);
  });

test('a restarted standby keeps the copy it first forked from',
  /** Verify a copy the standby wrote itself is never taken as the rollback copy. */
  t => {
    const zero = twoNewFolders(t);
    zero.nextLineage(SOURCE, BACKUP, RESTARTED);
    zero.logMessages('zero-green', restoring(SOURCE), settingUp(BACKUP), restoring(BACKUP), settingUp(RESTARTED));
    assert.equal(zero.run().status, 0);
    assert.deepEqual([zero.lineage('active'), zero.lineage('previous')], [RESTARTED, SOURCE]);
    assert.deepEqual(kept(zero), [false, true, false]);
    assert.equal(zero.dataExists(`litestream/${RESTARTED}`), true);
  });

test('a logged backup with no folder is not replaced by another new folder',
  /** Verify the folder count is not trusted when the log names a different backup. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage(OLDEST, true);
    zero.nextLineage(BACKUP);
    zero.logMessages('zero-green', settingUp(RESTARTED));
    assert.equal(zero.run().status, 0);
    assert.equal(zero.lineage('active'), 'unknown');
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
  /** Verify a later poll deletes nothing once the serving Zero has moved to a new copy. */
  t => {
    const zero = deferredPrune(t);
    zero.logMessages('zero-green', restoring(SOURCE), settingUp(BACKUP), settingUp(RESTARTED));
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.dataExists(`litestream/${RESTARTED}`), true);
    assert.deepEqual(kept(zero), [true, true, true]);
    assert.match(result.stderr, /zero-green now writes lineage 1796434999999, not 1796434255136; litestream prune skipped/);
  });

test('a deferred prune deletes nothing when the serving Zero log cannot be read',
  /** Verify an unreadable log skips the prune, since the copy being written is unknown. */
  t => {
    const zero = deferredPrune(t);
    writeFileSync(join(zero.directory, 'logs-fails-zero-green'), '');
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual([OLDEST, RESTARTED].map(id => zero.dataExists(`litestream/${id}`)), [true, true]);
    assert.match(result.stderr, /zero-green log could not be read; litestream prune skipped this release/);
  });

test('a reworded log keeps the new-folder rule and says the prune is skipped',
  /** Verify unreadable names leave unknown recorded, delete nothing, and say so. */
  t => {
    const zero = twoNewFolders(t);
    zero.logMessages('zero-green', `backing up to file:///data/litestream/${BACKUP}`);
    const result = zero.run();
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
    const result = zero.run();
    assert.equal(zero.lineage('active'), 'unknown');
    assert.equal(zero.dataExists(`litestream/${OLDEST}`), true);
    assert.match(result.stderr, /zero-green log gave no usable backup lineage; litestream prune skipped this release/);
  });

test('crash recovery takes both lineage names from the standby log and prunes',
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
    assert.equal(zero.run().status, 0);
    assert.deepEqual([zero.lineage('active'), zero.lineage('previous')], [BACKUP, SOURCE]);
    assert.deepEqual(kept(zero), [false, true, true]);
  });

test('a failed lineage-marker write does not leave active-slot or .env pointing at the torn-down standby',
  /** Verify active-slot and .env remain unchanged if lineage persistence fails. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.config, 'active-lineage.new'));
    zero.nextLineage('lin-new-green');
    assert.equal(zero.run().status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.doesNotMatch(zero.reports(), /running .*zero@sha256:b/);
    zero.run();
    assert.doesNotMatch(zero.reports(), /running .*zero@sha256:b/);
  });

test('kill after nft redirect leaves standby serving while active-slot still names blue',
  /** Verify a kill right after nft redirect leaves standby serving on the next restart. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAtNft();
    zero.run();
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.nftPort(), '24848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD, 'zero-green': NEW});
  });

test('crash recovery after nft redirect preserves the serving standby and finishes handover',
  /** Verify recovery after nft redirect commits state cleanly without stopping standby. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const resumed = zero.run();
    assert.equal(resumed.status, 0, resumed.stderr);
    assert.equal(zero.order().includes('stop:zero-green'), false);
    assert.equal(zero.order().includes('rm:zero-green'), false);
    assert.equal(composed(zero.calls()).includes('up b'), false);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.equal(zero.nftPort(), '24848');
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.match(zero.reports(), /running .*zero@sha256:b/);
  });

test('teardown_slot keeps slot data and logs when the container cannot be stopped',
  /** Verify teardown_slot preserves replica data when Docker stop and rm fail. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.breakTeardown('zero-blue');
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.nftPort(), '24848');
    assert.equal(zero.dataExists('blue/replica.db'), true);
    assert.match(result.stderr, /could not stop zero-blue/);
  });

test('start.sh and ge-zero-release.sh serialize slot selection, container start, and redirect',
  /** Verify start.sh and release poller both hold the shared swap lock exclusively. */
  async t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    const env = {
      ...process.env,
      PATH: `${zero.bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: zero.config,
      GE_ZERO_DATA_DIR: zero.dataDir,
      GE_NFT_BIN: join(zero.bin, 'nft'),
      GE_ZERO_RELEASE_BIN: script,
      TEST_STATE: zero.directory,
    };
    const gate = join(zero.directory, 'up-gate-zero-green');
    assert.equal(spawnSync('mkfifo', [gate]).status, 0);
    writeFileSync(join(zero.directory, 'signal-login'), '');
    let releaseProc: ReturnType<typeof spawn> | undefined;
    let startProc: ReturnType<typeof spawn> | undefined;
    t.after(/** Unblock FIFO and terminate spawned processes on assertion failure. */ () => {
      try { writeFileSync(gate, 'go\n'); } catch {}
      releaseProc?.kill('SIGKILL');
      startProc?.kill('SIGKILL');
    });
    releaseProc = spawn('bash', [script, '--once'], {env});
    await waitStdoutHook(releaseProc, 'HOOK_UP_zero-green');
    assert.notEqual(trySwapLock(lockFile), 0, 'release poller must hold shared swap lock while updating standby');
    startProc = spawn('bash', [startScript], {env});
    await waitStdoutHook(startProc, 'HOOK_LOGIN');
    assert.equal(zero.order().includes('stop:zero-green'), false);
    writeFileSync(gate, 'go\n');
    const [releaseCode, startCode] = await Promise.all([
      new Promise<number | null>(resolve => releaseProc.on('close', code => resolve(code))),
      new Promise<number | null>(resolve => startProc.on('close', code => resolve(code))),
    ]);
    assert.equal(releaseCode, 0);
    assert.equal(startCode, 0);
    assert.equal(trySwapLock(lockFile), 0, 'lock must be released when handover finishes');
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.nftPort(), '24848');
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.deepEqual(zero.order().filter(step => step.startsWith('nft:')), ['nft:24848', 'nft:24848']);
  });

test('start.sh holds the shared swap lock across slot selection through redirect',
  /** Verify start.sh holds the shared lock while starting the active slot before redirect. */
  async t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const lockFile = join(zero.directory, 'ge-zero-swap.lock');
    const gate = join(zero.directory, 'up-gate-zero-blue');
    assert.equal(spawnSync('mkfifo', [gate]).status, 0);
    let startProc: ReturnType<typeof spawn> | undefined;
    t.after(/** Unblock FIFO and terminate start.sh child on failure. */ () => {
      try { writeFileSync(gate, 'go\n'); } catch {}
      startProc?.kill('SIGKILL');
    });
    const env = {
      ...process.env,
      PATH: `${zero.bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: zero.config,
      GE_ZERO_DATA_DIR: zero.dataDir,
      GE_NFT_BIN: join(zero.bin, 'nft'),
      GE_ZERO_RELEASE_BIN: script,
      TEST_STATE: zero.directory,
    };
    startProc = spawn('bash', [startScript], {env});
    await waitStdoutHook(startProc, 'HOOK_UP_zero-blue');
    assert.notEqual(trySwapLock(lockFile), 0, 'start.sh must hold shared swap lock during slot start and redirect');
    writeFileSync(gate, 'go\n');
    const code = await new Promise<number | null>(resolve => startProc.on('close', c => resolve(c)));
    assert.equal(code, 0);
    assert.equal(trySwapLock(lockFile), 0, 'start.sh must release lock after exit');
  });

test('ensure_slot_dir rejects symlinks inside writable data_dir before chmod',
  /** Verify container-controlled symlinks cannot redirect root chmod/chown. */
  () => {
    const dir = mkdtempSync(join(tmpdir(), 'ge-zero-symlink-'));
    const dataDir = join(dir, 'data');
    const outside = join(dir, 'outside');
    mkdirSync(dataDir);
    mkdirSync(outside);
    chmodSync(outside, 0o700);
    assert.equal(spawnSync('ln', ['-s', outside, join(dataDir, 'litestream')]).status, 0);
    try {
      const res = spawnSync('bash', [script, '--ensure-slot-dirs', 'green'], {
        encoding: 'utf8',
        env: {...process.env, GE_ZERO_CONFIG_DIR: join(dir, 'config'), GE_ZERO_DATA_DIR: dataDir},
      });
      assert.notEqual(res.status, 0, 'symlink target must be rejected');
      assert.match(res.stderr, /symlink|outside/);
    } finally {
      rmSync(dir, {recursive: true, force: true});
    }
  });

test('interrupted swap after write_slot_state records pending-retire for next poll cleanup',
  /** Verify kill before retire leaves pending-retire marker on disk for reconciliation. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAt('stop');
    zero.run();
    assert.equal(zero.activeSlot(), 'green');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD, 'zero-green': NEW});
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
    const resumed = zero.run();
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
    const res = zero.run();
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
    zero.seedLineage('lin-active-blue', true);
    zero.seedLineage('lin-new-green');
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    assert.equal(zero.run().status, 0);
    assert.equal(readFileSync(join(zero.config, 'active-lineage'), 'utf8').trim(), 'unknown');
  });

test('unknown active-lineage prevents pruning of prior slot backups on the next swap',
  /** Verify unknown active-lineage propagates to previous-lineage and skips pruning safely. */
  t => {
    const zero = vm(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}), undefined, 'green');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${NEW}\n`);
    writeFileSync(join(zero.config, 'active-lineage'), 'unknown\n');
    zero.seedLineage('lin-new-green');
    zero.nextLineage('lin-new-blue');
    assert.equal(zero.run().status, 0);
    assert.equal(zero.dataExists('litestream/lin-new-green'), true);
    assert.equal(zero.dataExists('litestream/lin-new-blue'), true);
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
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.doesNotMatch(zero.reports(), /running .*zero@sha256:b/);
  });

test('prune_lineages skips directory-fd pruning if litestream becomes a symlink',
  /** Verify prune_lineages refuses to traverse a container-created symlink at data/litestream. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const outside = join(zero.directory, 'outside-target');
    mkdirSync(outside);
    writeFileSync(join(outside, 'keep.txt'), 'safe');
    zero.seedLineage('lin-oldest');
    zero.seedLineage('lin-active-blue', true);
    zero.nextLineage('lin-new-green');
    writeFileSync(join(zero.directory, 'symlink-litestream-on-stop'), outside);
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(existsSync(join(outside, 'keep.txt')), true);
    assert.match(res.stderr, /skipping litestream prune on unsafe litestream dir/);
  });

test('ambiguous zero-lineage swap records unknown active-lineage so next swap preserves prior backups',
  /** Verify ambiguous lineage discovery stores unknown rather than retaining a stale pointer. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage('lin-active-blue', true);
    assert.equal(zero.run().status, 0);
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
    const res = zero.run();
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
    zero.nextLineage('lin-new-green');
    zero.failNftPort('14848');
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(zero.nftPort(), '24848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD, 'zero-green': NEW});
    assert.match(res.stderr, /redirect rollback failed; keeping serving zero-green/);
  });

test('legacy boot refuses to delete replica files when legacy container stop and rm fail',
  /** Verify start.sh keeps legacy replica files and state untouched if ge-zero-zero-1 stays running. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.breakTeardown('ge-zero-zero-1');
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.notEqual(res.status, 0);
    assert.equal(zero.dataExists('replica.db'), true);
    assert.equal(zero.activeSlot(), 'legacy');
  });

test('failed pre-lock startup secret fetch leaves release staging files intact',
  /** Verify start.sh EXIT trap uses invocation-scoped temp files and never deletes .env.new or active-slot.new. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined);
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env.new'), 'RELEASE_STAGED=1\n');
    writeFileSync(join(zero.config, 'active-slot.new'), 'green\n');
    writeFileSync(join(zero.bin, 'curl'), '#!/usr/bin/env bash\nexit 22\n');
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.notEqual(res.status, 0);
    assert.equal(readFileSync(join(zero.config, '.env.new'), 'utf8'), 'RELEASE_STAGED=1\n');
    assert.equal(readFileSync(join(zero.config, 'active-slot.new'), 'utf8'), 'green\n');
  });

test('partial state-commit rename failure after .env move restores prior .env, active-slot, and lineages',
  /** Verify restore_state_file rolls back earlier moves when the final active-slot rename fails. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage('lin-prev');
    writeFileSync(join(zero.config, 'previous-lineage'), 'lin-prev\n');
    zero.seedLineage('lin-active-blue', true);
    zero.nextLineage('lin-new-green');
    zero.failMv('active-slot');
    assert.equal(zero.run().status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.match(zero.env(), new RegExp(`GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${OLD}`));
    assert.equal(readFileSync(join(zero.config, 'previous-lineage'), 'utf8').trim(), 'lin-prev');
    assert.equal(readFileSync(join(zero.config, 'active-lineage'), 'utf8').trim(), 'lin-active-blue');
    assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  });

test('failed-image does not suppress crash recovery when port 4848 already targets standby',
  /** Verify next poll still reconciles a serving standby even if rollback left failed-image untouched. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}));
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'images'), `${OLD}\n${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    writeFileSync(join(zero.config, 'failed-image'), `${NEW} ${'c'.repeat(40)} a1\n`);
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
  });

test('legacy boot leaves ge-zero-zero-1 and replica files intact if blue slot startup fails',
  /** Verify failed blue slot startup aborts legacy migration before retiring ge-zero-zero-1. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined, OLD, 'legacy');
    t.after(zero.clean);
    zero.upErrors(OLD);
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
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
    assert.equal(zero.run().status, 0);
    assert.equal(zero.nftPort(), '24848');
    zero.release(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}));
    assert.equal(zero.run().status, 0);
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
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.match(zero.reports(), /running .*zero@sha256:a.* attempt rollback/);
  });

test('legacy retire failure in start.sh clears redirect and stops untracked blue container',
  /** Verify start.sh does not leave 4848 redirected to untracked zero-blue when --retire-legacy fails. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.breakTeardown('ge-zero-zero-1');
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.notEqual(res.status, 0);
    assert.equal(zero.nftPort(), '');
    assert.deepEqual(zero.runningContainers(), {'ge-zero-zero-1': OLD});
    assert.equal(zero.activeSlot(), 'legacy');
  });

test('interrupted legacy migration with migrated .env and missing active-slot recovers on restart',
  /** Verify start.sh falls back to GE_ZERO_BLUE_IMAGE if .env replaced GE_ZERO_IMAGE before active-slot landed. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    writeFileSync(join(zero.config, '.env'), `GE_ZERO_BLUE_IMAGE=${OLD}\nGE_ZERO_GREEN_IMAGE=${OLD}\n`);
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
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
    const missingDel = spawnSync(join(zero.bin, 'nft'), ['-f', '-'], {
      encoding: 'utf8',
      env: {...process.env, TEST_STATE: zero.directory},
      input: 'delete table inet ge_zero_redirect\n',
    });
    assert.notEqual(missingDel.status, 0);
    assert.equal(zero.run().status, 0);
    const duplicateCreate = spawnSync(join(zero.bin, 'nft'), ['-f', '-'], {
      encoding: 'utf8',
      env: {...process.env, TEST_STATE: zero.directory},
      input: 'create table inet ge_zero_redirect\n',
    });
    assert.notEqual(duplicateCreate.status, 0);
  });

test('teardown_slot returns failure when compose rm fails and pending-retire tries once without looping',
  /** Verify rm failure preserves pending-retire on swap, then single bounded poll retry clears it. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.failRm('zero-blue');
    assert.equal(zero.run().status, 0);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.hasStoppedContainer('zero-blue'), true);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), true);
    const second = zero.run();
    assert.equal(second.status, 0);
    assert.match(second.stderr, /deferred retirement of blue failed; clearing pending-retire/);
    assert.equal(existsSync(join(zero.config, 'pending-retire')), false);
    const afterSecond = zero.calls();
    assert.equal(zero.run().status, 0);
    assert.equal(zero.calls(), afterSecond);
  });

test('same-image poll installs missing nft redirect before reporting active slot running',
  /** Verify same-image reconciliation recreates missing ge_zero_redirect table for active-slot. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    assert.equal(zero.nftPort(), '');
    const res = zero.run();
    assert.equal(res.status, 0);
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
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.equal(zero.activeSlot(), 'blue');
  });

test('start.sh keeps serving blue if --retire-legacy errors after ge-zero-zero-1 already stopped',
  /** Verify start.sh does not clear redirect or stop zero-blue when ge-zero-zero-1 is no longer running. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.failPs('ge-zero-zero-1');
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.notEqual(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  });

test('start.sh keeps serving blue if --clear-redirect fails while undoing legacy retire failure',
  /** Verify --clear-redirect failure prevents stopping zero-blue behind an active redirect. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.breakTeardown('ge-zero-zero-1');
    writeFileSync(join(zero.bin, 'nft'), `#!/usr/bin/env bash
if [ "\${1:-}" = delete ]; then exit 1; fi
rule="$(cat)"
port="$(sed -n 's/.*redirect to :\\([0-9]*\\).*/\\1/p' <<<"$rule" | head -n 1)"
printf '%s\\n' "$port" >"$TEST_STATE/nft-port"
printf '%s\\n' "$rule" >"$TEST_STATE/nft-rule"
`);
    chmodSync(join(zero.bin, 'nft'), 0o700);
    const res = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.notEqual(res.status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD, 'ge-zero-zero-1': OLD});
  });

test('start.sh redirects traffic to active slot before stopping standby and fails if stop errors',
  /** Verify start.sh moves nft 4848 redirect before stopping the other slot and surfaces stop errors. */
  t => {
    const startScript = new URL('../../../infra/zero/start.sh', import.meta.url).pathname;
    const zero = vm(undefined);
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${OLD}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    const env = {
      ...process.env,
      PATH: `${zero.bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: zero.config,
      GE_ZERO_DATA_DIR: zero.dataDir,
      GE_NFT_BIN: join(zero.bin, 'nft'),
      GE_ZERO_RELEASE_BIN: script,
      TEST_STATE: zero.directory,
    };
    const ok = spawnSync('bash', [startScript], {encoding: 'utf8', env});
    assert.equal(ok.status, 0, ok.stderr);
    const order = zero.order();
    assert.equal(order.indexOf('nft:14848') < order.indexOf('stop:zero-green'), true, JSON.stringify(order));

    const broken = vm(undefined);
    t.after(broken.clean);
    broken.breakTeardown('zero-green');
    const fail = spawnSync('bash', [startScript], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${broken.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: broken.config,
        GE_ZERO_DATA_DIR: broken.dataDir,
        GE_NFT_BIN: join(broken.bin, 'nft'),
        GE_ZERO_RELEASE_BIN: script,
        TEST_STATE: broken.directory,
      },
    });
    assert.notEqual(fail.status, 0);
  });

test('legacy first-cutover rolls back nft redirect, standby container, and preserves legacy replica when active-slot mv fails',
  /** Verify state commit rollback from legacy deletes redirect, cleans green, and preserves legacy replica.db. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'legacy');
    t.after(zero.clean);
    zero.failMv('active-slot');
    const res = zero.run();
    assert.equal(res.status, 0);
    assert.equal(zero.activeSlot(), 'legacy');
    assert.equal(zero.nftPort(), '');
    assert.equal(zero.dataExists('replica.db'), true);
    assert.equal(zero.dataExists('green'), false);
    assert.deepEqual(zero.runningContainers(), {'ge-zero-zero-1': OLD});
    assert.doesNotMatch(zero.reports(), /running /);
  });
