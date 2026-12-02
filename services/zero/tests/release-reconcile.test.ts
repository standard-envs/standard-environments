import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {existsSync, mkdirSync, readFileSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';
import test from 'node:test';
import {NEW, OLD, THIRD, composed, script, vm, waitStdoutHook} from './release-helpers.ts';

test('first cutover skips Litestream lineage pruning when previous-lineage is empty',
  /** Verify prune_lineages preserves existing restore history until a non-empty previous-lineage exists. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, 'legacy');
    t.after(zero.clean);
    zero.seedLineage('lin-preexisting');
    zero.nextLineage('lin-green');
    const res = zero.run();
    assert.equal(res.status, 0, res.stderr);
    assert.equal(zero.dataExists('litestream/lin-green'), true);
    assert.equal(zero.dataExists('litestream/lin-preexisting'), true);
  });

test('nftables output chain restricts port 4848 redirect to local destinations',
  /** Verify output nat chain includes fib daddr type local so outbound remote :4848 traffic is unaffected. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const res = zero.run();
    assert.equal(res.status, 0, res.stderr);
    assert.match(zero.nftRule(), /chain output \{[^}]*fib daddr type local tcp dport 4848 redirect to :24848/);
  });

test('same-image poll cleans up a warmed standby left running by a pre-redirect crash on blue or legacy',
  /** Verify stale-standby crash marker tears down orphaned standby containers after a pre-redirect SIGKILL. */
  t => {
    for (const initialSlot of ['blue', 'legacy'] as const) {
      const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), undefined, initialSlot);
      t.after(zero.clean);
      zero.killAfterUp('zero-green');
      assert.equal(zero.run().signal, 'SIGKILL');
      assert.equal(zero.runningContainers()['zero-green'], NEW);
      zero.release(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
      const res = zero.run();
      assert.equal(res.status, 0, res.stderr);
      const expected = initialSlot === 'legacy' ? 'ge-zero-zero-1' : 'zero-blue';
      assert.deepEqual(zero.runningContainers(), {[expected]: OLD});
      assert.equal(zero.dataExists('green'), false);
    }
  });

test('consumed stale-standby crash marker does not restart teardown after kill',
  /** Verify stale-standby marker is removed before teardown so interrupted cleanup never loops across polls. */
  t => {
    const interrupted = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(interrupted.clean);
    interrupted.killAfterUp('zero-green');
    assert.equal(interrupted.run().signal, 'SIGKILL');
    interrupted.release(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    interrupted.killAt('stop');
    assert.equal(interrupted.run().signal, 'SIGKILL');
    const callsAfterKill = interrupted.calls();
    assert.equal(interrupted.run().status, 0);
    assert.equal(interrupted.calls(), callsAfterKill);
  });

test('unremovable stale-standby marker skips teardown without polling across ticks',
  /** Verify unremovable marker deletion fails closed via rm stub once per daemon loop and bare lock_file paths work. */
  t => {
    const locked = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(locked.clean);
    locked.killAfterUp('zero-green');
    assert.equal(locked.run().signal, 'SIGKILL');
    locked.release(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    locked.failStaleRm();
    const first = locked.run();
    assert.equal(first.status, 0);
    assert.match(first.stderr, /cannot remove ge-zero-stale-standby/);
    const callsAfterFirst = locked.calls();
    assert.equal(locked.run().status, 0);
    assert.equal(locked.calls(), callsAfterFirst);

    const env = {
      ...process.env,
      PATH: `${locked.bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: locked.config,
      GE_ZERO_DATA_DIR: locked.dataDir,
      GE_NFT_BIN: join(locked.bin, 'nft'),
      SCRIPT_PATH: script,
      TEST_STATE: locked.directory,
    };
    const daemonLoop = spawnSync('bash', ['-c', 'set +e; apply_once_src="$(sed \'/^case /,$d\' "$SCRIPT_PATH")"; eval "$apply_once_src"; apply_once; apply_once'], {
      encoding: 'utf8',
      env,
    });
    assert.equal(daemonLoop.status, 0);
    assert.equal([...daemonLoop.stderr.matchAll(/cannot remove ge-zero-stale-standby/g)].length, 1);

    const bare = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(bare.clean);
    const bareRes = spawnSync('bash', [script, '--once'], {
      cwd: bare.directory,
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${bare.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: bare.config,
        GE_ZERO_DATA_DIR: bare.dataDir,
        GE_ZERO_LOCK_FILE: 'release.lock',
        GE_NFT_BIN: join(bare.bin, 'nft'),
        TEST_STATE: bare.directory,
      },
    });
    assert.equal(bareRes.status, 0, bareRes.stderr);
    assert.equal(bare.activeSlot(), 'green');
  });

test('committed swap succeeds even if stale-standby marker unlink fails after write_slot_state',
  /** Verify marker unlink failure after write_slot_state never turns a committed swap into a failure. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const hookSrc = [
      'apply_once_src="$(sed \'/^case /,$d\' "$SCRIPT_PATH")"',
      'eval "$apply_once_src"',
      'write_slot_state() { touch "$TEST_STATE/rm-stale-fails"; printf \'green\\n\' >"$config_dir/active-slot"; printf \'GE_ZERO_BLUE_IMAGE=%s\\nGE_ZERO_GREEN_IMAGE=%s\\n\' "$4" "$3" >"$config_dir/.env"; }',
      'apply_once',
    ].join('\n');
    const res = spawnSync('bash', ['-c', hookSrc], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        SCRIPT_PATH: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.equal(res.status, 0, res.stderr);
    assert.equal(zero.activeSlot(), 'green');
    assert.match(zero.reports(), /running .*zero@sha256:b/);
  });

test('failed or missing nft probe preserves serving standby and avoids writing failed-image',
  /** Verify nft list errors and missing nft binaries never mistake probe failures for an absent redirect or bad image. */
  t => {
    const nftErr = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}), undefined, 'legacy');
    t.after(nftErr.clean);
    mkdirSync(join(nftErr.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(nftErr.directory, 'ge-zero-stale-standby'), 'green\n');
    writeFileSync(join(nftErr.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(nftErr.directory, 'nft-port'), '24848\n');
    writeFileSync(join(nftErr.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :24848 }\n}\n');
    nftErr.failNftList();
    assert.match(nftErr.run().stderr, /nft list failed/);
    assert.equal(nftErr.runningContainers()['zero-green'], NEW);

    const missingNft = spawnSync('bash', [script, '--once'], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${nftErr.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: nftErr.config,
        GE_ZERO_DATA_DIR: nftErr.dataDir,
        GE_NFT_BIN: join(nftErr.directory, 'missing-nft'),
        TEST_STATE: nftErr.directory,
      },
    });
    assert.equal(missingNft.status, 0);
    assert.match(missingNft.stderr, /nft binary missing/);
    assert.equal(nftErr.runningContainers()['zero-green'], NEW);

    const retry = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(retry.clean);
    retry.failNftList();
    const failedProbe = retry.run();
    assert.equal(failedProbe.status, 0);
    assert.equal(retry.activeSlot(), 'blue');
    assert.equal(retry.activeImage(), OLD);
    assert.deepEqual(retry.runningContainers(), {'zero-blue': OLD});
    assert.deepEqual(composed(retry.calls()), []);
    assert.equal(retry.nftPort(), '');
    assert.doesNotMatch(retry.reports(), /could not start/);
    assert.equal(existsSync(join(retry.config, 'failed-image')), false);
    retry.fixNftList();
    assert.equal(retry.run().status, 0);
    assert.equal(retry.activeSlot(), 'green');
    assert.equal(retry.activeImage(), NEW);

    writeFileSync(join(retry.config, 'failed-image'), `${THIRD} ${'d'.repeat(40)} \n`);
    retry.release(JSON.stringify({image: THIRD, commit: 'd'.repeat(40)}));
    retry.failNftList();
    assert.match(retry.run().stderr, /nft list failed/);
  });

test('stale-standby crash marker refuses symlinks at marker or temp path and never writes under data_dir',
  /** Verify swap_to_standby refuses symlinks at ge-zero-stale-standby(.new) and creates no marker in data_dir. */
  t => {
    for (const markerName of ['ge-zero-stale-standby.new', 'ge-zero-stale-standby']) {
      const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
      t.after(zero.clean);
      const hostTarget = join(zero.directory, 'host-secret-target');
      writeFileSync(hostTarget, 'original-content\n');
      assert.equal(spawnSync('ln', ['-s', hostTarget, join(zero.directory, markerName)]).status, 0);
      const res = zero.run();
      assert.equal(res.status, 0, res.stderr);
      assert.equal(readFileSync(hostTarget, 'utf8'), 'original-content\n');
      assert.equal(zero.activeSlot(), 'blue');
      assert.equal(existsSync(join(zero.dataDir, '.stale-standby')), false);
      assert.equal(existsSync(join(zero.dataDir, '.stale-standby.new')), false);
    }
  });

test('failed release deduplication and attempt reporting verify single-field commit and attempt changes',
  /** Verify identical release skips while changing commit alone or attempt alone triggers retry and report. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}), NEW);
    t.after(zero.clean);
    zero.run();
    const afterFirst = zero.calls();
    zero.run();
    assert.equal(zero.calls(), afterFirst, 'identical release is skipped on retry');
    zero.release(JSON.stringify({image: NEW, commit: 'd'.repeat(40), attempt: 'a1'}));
    zero.run();
    const afterCommitChange = zero.calls();
    assert.match(afterCommitChange.slice(afterFirst.length), /up --detach --wait zero-green/);
    zero.release(JSON.stringify({image: NEW, commit: 'd'.repeat(40), attempt: 'a2'}));
    zero.run();
    assert.match(zero.calls().slice(afterCommitChange.length), /up --detach --wait zero-green/);
    zero.release(JSON.stringify({image: THIRD, commit: 'd'.repeat(40), attempt: 'a3'}));
    zero.run();
    assert.match(zero.reports(), /running .*zero@sha256:c.* attempt a3/);
  });

test('waitStdoutHook rejects on timeout when child stalls without emitting marker',
  /** Verify FIFO test helper rejects cleanly instead of hanging indefinitely on a stalled child. */
  async t => {
    const proc = spawn('sleep', ['30']);
    t.after(/** Ensure stalled child terminates after test completes. */ () => {
      proc.kill('SIGKILL');
    });
    await assert.rejects(() => waitStdoutHook(proc, 'NEVER_EMITTED', 50), /timed out.*NEVER_EMITTED/i);
  });

test('stale-standby cleanup still runs on the next poll after pending-retire clears in the same process',
  /** Verify pending-retire guard runs before setting stale_marker_checked so later ticks clean leftovers. */
  t => {
    const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    mkdirSync(join(zero.directory, 'data', 'green'), {recursive: true});
    writeFileSync(join(zero.directory, 'containers', 'zero-green'), `${NEW}\n`);
    writeFileSync(join(zero.directory, 'nft-port'), '14848\n');
    writeFileSync(join(zero.directory, 'nft-rule'), 'table inet ge_zero_redirect {\n  chain prerouting { tcp dport 4848 redirect to :14848 }\n}\n');
    writeFileSync(join(zero.config, 'pending-retire'), 'green|blue|old|\n');
    writeFileSync(join(zero.directory, 'ge-zero-stale-standby'), 'green\n');
    const res = spawnSync('bash', ['-c', 'set +e; apply_once_src="$(sed \'/^case /,$d\' "$SCRIPT_PATH")"; eval "$apply_once_src"; apply_once; apply_once'], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_NFT_BIN: join(zero.bin, 'nft'),
        SCRIPT_PATH: script,
        TEST_STATE: zero.directory,
      },
    });
    assert.equal(res.status, 0, res.stderr);
    assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
    assert.equal(zero.dataExists('green'), false);
    assert.equal(existsSync(join(zero.directory, 'ge-zero-stale-standby')), false);
  });

test('a swap creating multiple new lineages marks active lineage unknown and skips pruning',
  /** Verify ambiguous multi-lineage standby startups clear active-lineage and keep existing backups. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.seedLineage('lin-prev');
    zero.seedLineage('lin-active-blue', true);
    zero.nextLineage('lin-new-1', 'lin-new-2');
    const res = zero.run();
    assert.equal(res.status, 0, res.stderr);
    assert.equal(readFileSync(join(zero.config, 'active-lineage'), 'utf8').trim(), 'unknown');
    assert.equal(readFileSync(join(zero.config, 'previous-lineage'), 'utf8').trim(), 'lin-active-blue');
    for (const lin of ['lin-prev', 'lin-active-blue', 'lin-new-1', 'lin-new-2']) {
      assert.equal(zero.dataExists(`litestream/${lin}`), true, `expected ${lin} to remain`);
    }
  });

test('waitStdoutHook detaches stream and close listeners after settling',
  /** Verify waitStdoutHook removes stdout, stderr, and close listeners on resolve and timeout. */
  async t => {
    const resolved = spawn('bash', ['-c', 'echo READY; sleep 30']);
    t.after(/** Terminate helper child after resolve assertions. */ () => {
      resolved.kill('SIGKILL');
    });
    await waitStdoutHook(resolved, 'READY', 2000);
    assert.equal(resolved.stdout?.listenerCount('data'), 0);
    assert.equal(resolved.stderr?.listenerCount('data'), 0);
    assert.equal(resolved.listenerCount('close'), 0);

    const timedOut = spawn('sleep', ['30']);
    t.after(/** Terminate helper child after timeout assertions. */ () => {
      timedOut.kill('SIGKILL');
    });
    await assert.rejects(() => waitStdoutHook(timedOut, 'NEVER_EMITTED', 50), /timed out/i);
    assert.equal(timedOut.stdout?.listenerCount('data'), 0);
    assert.equal(timedOut.stderr?.listenerCount('data'), 0);
    assert.equal(timedOut.listenerCount('close'), 0);
  });
