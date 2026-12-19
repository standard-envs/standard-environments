import assert from 'node:assert/strict';
import {existsSync, readFileSync, renameSync, rmSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';
import test from 'node:test';
import {NEW, OLD, REGISTRY, THIRD, composed, script, spawnScript, vm} from './release-helpers.ts';

test('a new digest swaps to standby, redirects 4848 atomically before reporting, then retires old slot',
  /** Verify new digest triggers green swap, atomic redirect, report, and blue retirement. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.equal(zero.nftPort(), '24848');
    assert.match(zero.nftRule(), /chain prerouting[\s\S]*tcp dport 4848 redirect to :24848/);
    assert.match(zero.nftRule(), /chain output[\s\S]*tcp dport 4848 redirect to :24848/);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.dataExists('green'), true);
    assert.equal(zero.dataExists('blue'), false);
    assert.equal(zero.dataExists('litestream'), true);
    assert.match(zero.reports(), /running .*zero@sha256:b/);
    assert.deepEqual(zero.order(), ['prune', 'nft:24848', 'report', 'stop:zero-blue', 'rm:zero-blue', 'prune']);
  });

test('an active green slot swaps cleanly back to blue on 14848 and cleans green',
  /** Verify active green slot swaps back to blue and cleans green data directory. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'green');
    t.after(zero.clean);
    const first = zero.run();
    assert.equal(first.status, 0, first.stderr);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), NEW);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': NEW});
    assert.equal(zero.dataExists('green'), false);
  });

test('first transition from legacy container starts green on 24848, installs redirect before retiring ge-zero-zero-1, and cleans legacy files',
  /** Verify first cutover from legacy container starts green, redirects, then retires legacy. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'legacy');
    t.after(zero.clean);
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.equal(zero.nftPort(), '24848');
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.dataExists('replica.db'), false);
    assert.equal(zero.dataExists('replica.db-wal'), false);
    assert.equal(zero.dataExists('published.fingerprint'), false);
    assert.equal(zero.order().indexOf('nft:24848') < zero.order().indexOf('report'), true);
    assert.equal(zero.order().indexOf('report') < zero.order().indexOf('stop:ge-zero-zero-1'), true);
  });

for (const [slot, old] of [['blue', 'zero-blue'], ['green', 'zero-green'], ['legacy', 'ge-zero-zero-1']] as const) {
  test(`the serving ${slot} slot stays down once the standby takes the change log, so it cannot take it back (STA-477)`,
    /** Verify Docker does not restart the slot that lost the change log during a swap. */
    t => {
      const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, slot);
      t.after(zero.clean);
      const result = zero.run();
      assert.equal(result.status, 0, result.stderr);
      assert.equal(zero.order().includes(`restart:${old}`), false, zero.order().join(' '));
      assert.equal(Object.keys(zero.runningContainers()).length, 1);
    });
}

test('a failed standby gives the serving slot back its restart policy and starts it again',
  /** Verify an abandoned swap restores unless-stopped and restarts the slot that lost the change log. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
    assert.equal(zero.order().includes('restart:zero-blue'), false);
  });

/** Leave green serving and blue stopped at restart=no after a swap whose state commit and redirect rollback both failed. */
function strandedSwap() {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  zero.failMv('active-slot');
  zero.failNftPort('14848');
  zero.run();
  assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
  rmSync(join(zero.directory, 'nft-fail-on-port-14848'));
  return zero;
}

test('a poll that moves traffic back to the recorded slot tears the standby down before starting that slot again',
  /** Verify reconcile removes the stranded standby, which holds the change log, before restarting the active slot. */
  t => {
    const zero = strandedSwap();
    t.after(zero.clean);
    zero.release(JSON.stringify({image: OLD, commit: 'd'.repeat(40)}));
    assert.equal(zero.run().status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
    const order = zero.order();
    assert.notEqual(order.indexOf('start:zero-blue'), -1, order.join(' '));
    assert.equal(order.indexOf('rm:zero-green') < order.indexOf('start:zero-blue'), true, order.join(' '));
  });

test('a resumed swap that moves traffic back and then fails leaves the recorded slot running',
  /** Verify the resumed-swap branch tears down the old standby and restores the active before it can fail. */
  t => {
    const zero = strandedSwap();
    t.after(zero.clean);
    zero.release(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}));
    zero.registryDown();
    assert.equal(zero.run().status, 0);
    assert.equal(zero.nftPort(), '14848');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a swap whose restart policy cannot be set never starts the standby',
  /** Verify a failed docker update stops the swap before the standby can take the change log. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.failUpdate();
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.doesNotMatch(zero.calls(), /up --detach zero-green/);
    assert.match(zero.reports(), /could not start/);
  });

test('a failed standby that cannot be stopped leaves the serving slot at restart=no',
  /** Verify the old slot is not restarted while a standby that still holds the change log keeps running. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.breakTeardown('zero-green');
    assert.equal(zero.run().status, 0);
    assert.equal(zero.restartPolicy('zero-blue'), 'no');
    assert.equal(zero.runningContainers()['zero-blue'], undefined);
  });

test('a failed standby that stops but cannot be removed still gives the serving slot back',
  /** Verify a stopped standby whose rm failed does not keep the old slot down. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.failRm('zero-green');
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
    assert.equal(existsSync(join(zero.directory, 'ge-zero-stale-standby')), false);
  });

test('a poller killed after the standby starts gives the old slot back on the next poll',
  /** Verify crash cleanup tears down the stale standby and restores the slot left at restart=no. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAfterUp('zero-green');
    zero.run();
    assert.equal(zero.restartPolicy('zero-blue'), 'no');
    zero.release(JSON.stringify({image: OLD, commit: 'd'.repeat(40)}));
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a retried swap whose old standby cannot be removed gives the old slot back first',
  /** Verify the next poll of the same release restores the slot a killed poller left at restart=no. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAfterUp('zero-green');
    zero.run();
    assert.equal(zero.restartPolicy('zero-blue'), 'no');
    zero.failRm('zero-green');
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a restart policy that could not be restored is tried again on the next poll',
  /** Verify a failed restore keeps the stale marker, so a failed-image poll still restarts the old slot. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.failRestoreOnce();
    zero.run();
    assert.deepEqual(zero.runningContainers(), {});
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a serving slot that fails to start again after a failed standby is started on the next poll',
  /** Verify a failed docker start in restore_slot keeps the stale marker, so the next poll retries it. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.failStartOnce('zero-blue');
    zero.run();
    assert.deepEqual(zero.runningContainers(), {});
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a failed stale-standby cleanup keeps its marker even when it could not be written again',
  /** Verify cleanup removes the marker only after the standby is gone, so no rewrite can lose the retry. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.breakTeardown('zero-green');
    zero.run();
    assert.equal(existsSync(join(zero.directory, 'ge-zero-stale-standby')), true);
    zero.failMv(join(zero.directory, 'ge-zero-stale-standby'));
    const res = zero.run();
    assert.equal(readFileSync(join(zero.directory, 'ge-zero-stale-standby'), 'utf8').trim(), 'green');
    assert.match(res.stderr, /retrying in 30s/);
  });

test('a stale-standby cleanup tears the standby down before its marker removal fails, and says so',
  /** Verify a marker that cannot be removed neither skips the teardown nor fails silently. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.breakTeardown('zero-green');
    zero.run();
    rmSync(join(zero.directory, 'stop-fails-zero-green'));
    zero.failStaleRm();
    const res = zero.run();
    assert.equal('zero-green' in zero.runningContainers(), false);
    assert.match(res.stderr, /cannot remove ge-zero-stale-standby marker/);
  });

test('a boot hold that cannot stop a restarting slot fails so the active slot is not started beside it',
  /** Verify a failed stop of a restarting slot is reported as unheld (2), since its pending restart still fires. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    zero.restarting('zero-blue');
    zero.breakTeardown('zero-blue');
    const res = spawnScript([script, '--hold-restart', 'blue'], zero.spawnEnv());
    assert.equal(res.status, 2);
    assert.match(res.stderr, /could not stop restarting ge-zero-zero-blue-1/);
  });

test('a stale standby that cannot be recorded is reported instead of promising a retry',
  /** Verify reconcile logs a failed marker write after a failed restore rather than claiming it is armed. */
  t => {
    const zero = rolledBackWhileGreenServes('zero-blue');
    t.after(zero.clean);
    rmSync(join(zero.directory, 'restore-fails-once'));
    zero.breakTeardown('zero-green');
    zero.failMv(join(zero.directory, 'ge-zero-stale-standby'));
    const res = zero.locked();
    assert.match(res.stderr, /could not record stale standby zero-green/);
    assert.equal(existsSync(join(zero.directory, 'ge-zero-stale-standby')), false);
  });

test('a fresh swap whose stale marker cannot be written never starts the standby or holds the serving slot',
  /** Verify swap_to_standby stops at a failed marker write, before restart=no or wait_healthy can run. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.failMv(join(zero.directory, 'ge-zero-stale-standby'));
    const res = zero.locked();
    assert.match(res.stderr, /could not record stale standby zero-green/);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('retiring a legacy container that is restarting and cannot be stopped keeps its replica files',
  /** Verify --retire-legacy counts a restarting ge-zero-zero-1 as up, so it never deletes files under it. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    zero.restarting('ge-zero-zero-1');
    zero.breakTeardown('ge-zero-zero-1');
    const res = spawnScript([script, '--retire-legacy'], zero.spawnEnv());
    assert.notEqual(res.status, 0);
    assert.equal(zero.dataExists('replica.db'), true);
  });

test('--slot-up reports a restarting slot as up, a missing one as down, and a failed probe as unknown',
  /** Verify the one container probe start.sh shares: 0 up (running or restarting), 1 down, 2 when docker ps fails. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    /** Return the --slot-up exit code for one slot: 0 up, 1 down, 2 when Docker cannot say. */
    const slotUp = (slot: string) => spawnScript([script, '--slot-up', slot], zero.spawnEnv()).status;
    zero.restarting('zero-blue');
    assert.equal(slotUp('blue'), 0);
    assert.equal(slotUp('green'), 1);
    zero.failPs('zero-blue');
    assert.equal(slotUp('blue'), 2);
  });

test('restoring a restart policy from the command line takes the swap lock',
  /** Verify --restore-restart cannot change a policy while the poller is mid-swap. */
  t => {
    const zero = vm(undefined);
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'probe-swap-lock'), join(zero.directory, 'ge-zero-swap.lock'));
    const res = spawnScript([script, '--restore-restart', 'blue'], zero.spawnEnv());
    assert.equal(res.status, 0, res.stderr);
    assert.equal(readFileSync(join(zero.directory, 'probe-swap-lock-status'), 'utf8').trim(), '1');
  });

/** Leave a VM as a reboot mid-swap does: blue stopped at restart=no, green running at unless-stopped. */
function rebootedMidSwap() {
  const zero = vm(undefined);
  renameSync(join(zero.directory, 'containers', 'zero-blue'), join(zero.directory, 'containers', 'zero-blue.stopped'));
  writeFileSync(join(zero.directory, 'policy-zero-blue'), 'no\n');
  writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
  return zero;
}

test('a boot after a reboot mid-swap starts the active slot without a fight for the change log',
  /** Verify start.sh holds the running standby at restart=no and gives the active slot its policy back. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    const res = zero.start();
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
    assert.equal(zero.order().some(step => step.startsWith('restart:')), false);
  });

test('a boot whose active slot fails to start gives the held slot its restart policy back',
  /** Verify start.sh restores the slot it held when compose up fails, so something still serves. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'up-errors'), OLD);
    assert.notEqual(zero.start().status, 0);
    assert.equal(zero.runningContainers()['zero-green'], NEW);
    assert.equal(zero.restartPolicy('zero-green'), 'unless-stopped');
  });

test('a boot whose active slot starts but fails its health wait stops it before giving the held slot back',
  /** Verify start.sh never leaves the failed slot running beside the held slot it restarts. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    writeFileSync(join(zero.directory, 'exits-once'), OLD);
    assert.notEqual(zero.start().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.restartPolicy('zero-green'), 'unless-stopped');
  });

test('a boot that cannot hold the running slot at restart=no starts nothing beside it',
  /** Verify start.sh exits for a systemd retry instead of starting the active slot next to one at unless-stopped. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    zero.failUpdate();
    assert.notEqual(zero.start().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.order().some(step => step.startsWith('restart:')), false);
  });

test('a boot that cannot tell whether the other slot is running starts nothing beside it',
  /** Verify a failed docker ps probe exits for a systemd retry instead of reading as "not running". */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    zero.failPs('zero-green');
    assert.notEqual(zero.start().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
    assert.equal(zero.order().some(step => step.startsWith('restart:')), false);
  });

test('a boot holds a restarting slot at restart=no before the active slot starts',
  /** Verify a slot Docker is restarting is held, since it comes back holding the change log otherwise. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    zero.restarting('zero-green');
    const res = zero.start();
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.order().some(step => step.startsWith('restart:')), false);
  });

test('a boot stops a held slot that began restarting before its restart=no took effect',
  /** Verify the hold reads the slot again after restart=no, since docker update leaves a restart already scheduled. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    zero.restartsDuringHold('zero-green');
    const res = zero.start();
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.order().some(step => step.startsWith('restart:')), false);
  });

test('a boot that cannot read the held slot again after restart=no starts nothing beside it',
  /** Verify a failed second hold probe returns 2, so start.sh exits for a systemd retry instead of starting blue. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    zero.failPsAfterHold('zero-green');
    const res = zero.start();
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /could not tell whether ge-zero-zero-green-1 is running/);
    assert.deepEqual(zero.runningContainers(), {'zero-green': NEW});
  });

test('a boot that cannot give the active slot its restart policy back fails so systemd retries it',
  /** Verify a failed restore is not discarded, and the retry leaves the active slot at unless-stopped. */
  t => {
    const zero = rebootedMidSwap();
    t.after(zero.clean);
    zero.failRestoreOnce();
    assert.notEqual(zero.start().status, 0);
    assert.equal(zero.start().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

/** Leave the serving slot stopped at restart=no while green, at NEW, still holds the 4848 redirect. */
function rolledBackWhileGreenServes(serving: 'zero-blue' | 'ge-zero-zero-1') {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'rollback'}), undefined,
    serving === 'ge-zero-zero-1' ? 'legacy' : undefined);
  renameSync(join(zero.directory, 'containers', serving), join(zero.directory, 'containers', `${serving}.stopped`));
  writeFileSync(join(zero.directory, `policy-${serving}`), 'no\n');
  writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
  writeFileSync(join(zero.directory, 'nft-port'), '24848\n');
  writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
  zero.failRestoreOnce();
  return zero;
}

for (const serving of ['zero-blue', 'ge-zero-zero-1'] as const) {
  test(`a rollback that cannot restore ${serving} after removing green retries until it serves again`,
    /** Verify reconcile keeps the stale marker when abandoning the standby fails, so the restore is retried. */
    t => {
      const zero = rolledBackWhileGreenServes(serving);
      t.after(zero.clean);
      assert.equal(zero.locked().status, 0);
      assert.deepEqual(zero.runningContainers(), {[serving]: OLD});
      assert.equal(zero.restartPolicy(serving), 'unless-stopped');
    });
}

test('a newer release that cannot restore the active slot after removing a stranded standby retries it next poll',
  /** Verify the resumed-swap branch keeps the stale marker when abandoning the standby fails. */
  t => {
    const zero = strandedSwap();
    t.after(zero.clean);
    zero.release(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}));
    zero.failRestoreOnce();
    zero.run();
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a long-running poller retries a failed restore after an earlier pass already checked the marker',
  /** Verify a re-armed stale marker is acted on inside one poller process, as the service runs it. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'rollback'}));
    t.after(zero.clean);
    const result = spawnScript(['-c', [
      'source "$GE_ZERO_RELEASE_BIN"',
      'apply_once',
      'mv "$1/containers/zero-blue" "$1/containers/zero-blue.stopped"',
      'printf "no\\n" >"$1/policy-zero-blue"',
      'printf "%s\\n" "$2" >"$1/containers/zero-green"',
      'printf "24848\\n" >"$1/nft-port"',
      'printf "table inet ge_zero_redirect {\\n  chain prerouting { tcp dport 4848 redirect to :24848 }\\n}\\n" >"$1/nft-rule"',
      ': >"$1/restore-fails-once"',
      'apply_once',
    ].join('\n'), 'call', zero.directory, NEW], zero.spawnEnv());
    assert.equal(result.status, 0, result.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.restartPolicy('zero-blue'), 'unless-stopped');
  });

test('a legacy cutover at boot keeps the legacy container from taking the change log back',
  /** Verify start.sh holds ge-zero-zero-1 at restart=no before zero-blue starts. */
  t => {
    const zero = vm(undefined, undefined, 'legacy');
    t.after(zero.clean);
    const res = zero.start();
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.order().includes('restart:ge-zero-zero-1'), false);
  });

test('the image already running calls nothing',
  /** Verify unchanged digest skips compose operations. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    assert.equal(zero.run().status, 0);
    assert.equal(zero.calls(), '');
  });

test('the image already running is reported running when the VM has not said so',
  /** Verify an unchanged digest still publishes its report, marked as the Zero VM's. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    assert.equal(zero.run().status, 0);
    assert.equal(zero.calls(), '');
    assert.match(zero.reports(), /--data running .*zero@sha256:a{64} vm=zero$/m);
  });

test('every pass answers the write that woke it, even when the running image was reported before',
  /** Verify a second pass reports again: with no poll left, a write Deploy waits on must get its answer. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.run();
    zero.run();
    assert.equal(zero.reports().split('\n').filter(Boolean).length, 2);
  });

test('no zero.json yet, or one without a zero digest, keeps the running image',
  /** Verify missing or untrusted zero.json payloads leave the active container untouched. */
  t => {
    for (const body of [undefined, JSON.stringify({image: 'ghcr.io/rocicorp/zero:latest'}), 'not json',
      JSON.stringify({image: `${NEW}\nGE_EXTRA=1`}),
      JSON.stringify({image: `evil.example.test/p/ge/zero@sha256:${'b'.repeat(64)}`}),
      JSON.stringify({image: `us-east1-docker.pkg.dev/another-project/ge/zero@sha256:${'b'.repeat(64)}`})]) {
      const zero = vm(body);
      t.after(zero.clean);
      assert.equal(zero.run().status, 0);
      assert.equal(zero.activeSlot(), 'blue');
      assert.equal(zero.activeImage(), OLD);
      assert.equal(zero.calls(), '');
    }
  });

test('a failed standby swap leaves the active slot, replica data, and nftables redirect untouched',
  /** Verify unhealthy standby aborts cleanly without changing redirect or active slot. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    assert.equal(zero.run().status, 0, 'a failed swap never fails the poller');
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.equal(zero.nftPort(), '');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.dataExists('blue/replica.db'), true);
    assert.equal(zero.dataExists('green'), false);
    assert.match(zero.reports(), /could not start .*zero@sha256:b.*; keeping .*zero@sha256:a/);
    assert.deepEqual(composed(zero.calls()), ['pull b', 'up b', 'logs b', 'up b', 'logs b', 'stop b', 'rm b']);
  });

test('a failed nft redirect tears down standby and leaves the old slot running without reporting running',
  /** Verify nft redirect failure cleans up standby and reports swap failure. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.breakNft();
    assert.equal(zero.run().status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.equal(zero.nftPort(), '');
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.dataExists('green'), false);
    assert.doesNotMatch(zero.reports(), /running /);
    assert.match(zero.reports(), /could not start .*zero@sha256:b.*; keeping .*zero@sha256:a/);
  });

/** 2026-12-01: one exit during a swap rolled back a good image. Deploy 46653189588. */
test('a standby image that exits once and comes back finishes the swap',
  /** Verify transient single container exit during standby startup retries once and succeeds. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.exitOnce(NEW);
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.match(zero.reports(), /--data running \S+zero@sha256:b/);
    assert.doesNotMatch(zero.reports(), /could not start/);
    // The second `logs b` is the healthy standby's lineage names being read.
    assert.deepEqual(composed(zero.calls()), ['pull b', 'up b', 'logs b', 'up b', 'logs b', 'stop a', 'rm a']);
    assert.match(result.stderr, /^zero log of \S+zero@sha256:b/m);
  });

test('an up error on standby logs standby before teardown and keeps the active container untouched',
  /** Verify standby startup failure captures logs to stderr while keeping active slot untouched. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.upErrors(NEW);
    const result = zero.run();
    assert.match(result.stderr, /sha256:b{64} is not healthy; log of zero-green/);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
  });

test('an unreachable registry leaves the active slot running without disturbing it',
  /** Verify pull failure when registry is unreachable leaves the active slot running. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.registryDown();
    assert.equal(zero.run().status, 0);
    assert.match(zero.reports(), /could not start \S+sha256:b+; keeping \S+sha256:a+/);
    assert.doesNotMatch(zero.reports(), /may be down/);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.deepEqual(composed(zero.calls()), ['pull b']);
  });

test('a report that cannot be published is logged, and the pass still succeeds',
  /** Verify a failed publish logs a warning without failing the pass. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.breakReports();
    const result = zero.run();
    assert.equal(result.status, 0);
    assert.match(result.stderr, /could not publish the report to projects\/\S+\/topics\/ge-dev-release-reports/);
  });

test('a newer release retries a digest that failed before, even an identical one',
  /** Verify changed commit triggers retry even when the image digest already failed before. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.run();
    const afterFirst = zero.calls();
    zero.release(JSON.stringify({image: NEW, commit: 'e'.repeat(40)}));
    zero.run();
    assert.notEqual(zero.calls(), afterFirst, 'the new release tries the digest again');
  });

test('a digest that would not start is not retried on every poll; the next release is',
  /** Verify failed-image suppresses duplicate retries until a different release arrives. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.run();
    const afterFirst = zero.calls();
    assert.equal(zero.run().status, 0);
    assert.equal(zero.calls(), afterFirst, 'the healthy container is not stopped again for the same bad digest');
    zero.release(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}));
    zero.run();
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), THIRD);
  });

test('a Deploy rerun of the same release retries a digest that would not start',
  /** Verify changed attempt id retries an otherwise identical release descriptor. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}), NEW);
    t.after(zero.clean);
    zero.run();
    const afterFirst = zero.calls();
    zero.release(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a2'}));
    zero.run();
    assert.match(zero.calls().slice(afterFirst.length), /up --detach zero-green \| .*zero@sha256:b/);
  });

test('the report names the attempt Deploy wrote, so Deploy waits for this attempt alone',
  /** Verify guest-attribute report echoes the attempt id from zero.json. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}));
    t.after(zero.clean);
    assert.equal(zero.run().status, 0);
    assert.match(zero.reports(), /--data running \S+zero@sha256:b{64} attempt a1(\s|$)/);
  });

test('a kept digest is reported again for each new attempt',
  /** Verify same-image poll still writes a new report when the attempt id changes. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'a1'}));
    t.after(zero.clean);
    zero.run();
    zero.release(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'a2'}));
    zero.run();
    assert.equal(zero.calls(), '');
    assert.match(zero.reports(), /--data running \S+zero@sha256:a{64} attempt a2(\s|$)/);
  });

test('every metadata and bucket request the agent makes has a time limit, so one hung call cannot stall it',
  /** Verify the metadata and GCS calls pass --max-time; the Pub/Sub calls added later carry no new cap (Code 12). */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.run();
    const calls = zero.curls().trim().split('\n').filter(call => !call.includes('pubsub.googleapis.com'));
    assert.ok(calls.length >= 5, zero.curls());
    for (const call of calls) assert.match(call, /--max-time \d+/, call);
  });

test('rerunning the startup script restarts a running poller, so a new poller takes effect',
  /** Verify startup.sh restarts ge-zero-release.service on metadata script rerun. */
  () => {
    const startup = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
    assert.match(startup, /systemctl restart --no-block ge-zero-release\.service/);
  });

test('before the first bootstrap the poller waits instead of recording the digest as one that would not start',
  /** Verify missing zero.env defers release application without writing failed-image. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.withoutBootstrap();
    assert.equal(zero.run().status, 0);
    assert.equal(zero.calls(), '');
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    zero.bootstrap();
    zero.run();
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
  });

for (const verb of ['pull', 'up']) {
  test(`a poller killed at compose ${verb} leaves the digest unapplied, and the next poller applies it`,
    /** Verify crash during standby pull/up leaves active slot intact for next poll retry. */
    t => {
      const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
      t.after(zero.clean);
      zero.killAt(verb);
      assert.equal(zero.run().signal, 'SIGKILL');
      assert.equal(zero.activeSlot(), 'blue');
      assert.equal(zero.activeImage(), OLD);
      assert.equal(zero.run().status, 0);
      assert.equal(zero.activeSlot(), 'green');
      assert.equal(zero.activeImage(), NEW);
      assert.match(zero.calls(), /up --detach zero-green \| .*zero@sha256:b/);
    });
}

test('a full disk is freed before the pull, so the swap moves to the new image',
  /** Verify stale images are pruned prior to standby pull on a constrained disk. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.fillDisk(3);
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.match(zero.reports(), /running .*zero@sha256:b/);
  });

test('a good swap prunes before pull and after retiring old slot, leaving only the new image',
  /** Verify prune runs before standby pull and again after retiring the old container. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.fillDisk(3);
    assert.equal(zero.run().status, 0);
    assert.deepEqual(zero.order(), ['prune', 'nft:24848', 'report', 'stop:zero-blue', 'rm:zero-blue', 'prune']);
    assert.deepEqual(zero.images(), [NEW]);
  });

test('a prune that fails is logged, and the swap still reports running',
  /** Verify image prune failures warn without blocking swap completion or reporting. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.breakPrune();
    const result = zero.run();
    assert.equal(result.status, 0, result.stderr);
    assert.match(result.stderr, /image prune failed/);
    assert.equal(zero.activeImage(), NEW);
    assert.match(zero.reports(), /running .*zero@sha256:b/);
  });

test('a failed swap frees stale images before the pull and keeps the old image active',
  /** Verify failed standby startup still retains active slot after pre-pull prune. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.fillDisk(3);
    assert.equal(zero.run().status, 0);
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.match(zero.reports(), /could not start .*zero@sha256:b.*; keeping .*zero@sha256:a/);
    assert.deepEqual(zero.images(), [OLD, NEW]);
    assert.deepEqual(zero.order(), ['prune', 'stop:zero-green', 'rm:zero-green', 'start:zero-blue', 'report']);
  });

test('a poll that swaps nothing prunes nothing',
  /** Verify repeat polls on a known failed digest skip redundant docker image prunes. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
    t.after(zero.clean);
    zero.run();
    zero.run();
    assert.equal(zero.order().filter(step => step === 'prune').length, 1, 'only the swap that was tried pruned');
    zero.release(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    zero.run();
    assert.equal(zero.order().filter(step => step === 'prune').length, 1, 'a digest that already failed prunes nothing');
  });
