import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {NEW, OLD, THIRD, script, vm, waitStdoutHook} from './release-helpers.ts';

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
  /** Verify read-only runtime marker dir logs cleanup skip once per daemon loop and bare lock_file paths work. */
  t => {
    const runtimeDir = mkdtempSync(join(tmpdir(), 'ge-zero-ro-runtime-'));
    const locked = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(/** Restore writable permissions on temporary runtime dir before cleanup. */ () => {
      chmodSync(runtimeDir, 0o755);
      rmSync(runtimeDir, {recursive: true, force: true});
      locked.clean();
    });
    const env = {
      ...process.env,
      PATH: `${locked.bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: locked.config,
      GE_ZERO_DATA_DIR: locked.dataDir,
      GE_ZERO_LOCK_FILE: join(runtimeDir, 'ge-zero-swap.lock'),
      GE_NFT_BIN: join(locked.bin, 'nft'),
      TEST_STATE: locked.directory,
    };
    locked.killAfterUp('zero-green');
    assert.equal(spawnSync('bash', [script, '--once'], {encoding: 'utf8', env}).signal, 'SIGKILL');
    locked.release(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
    chmodSync(runtimeDir, 0o555);
    const first = spawnSync('bash', [script, '--once'], {encoding: 'utf8', env});
    assert.equal(first.status, 0);
    assert.match(first.stderr, /cannot remove ge-zero-stale-standby/);
    const callsAfterFirst = locked.calls();
    assert.equal(spawnSync('bash', [script, '--once'], {encoding: 'utf8', env}).status, 0);
    assert.equal(locked.calls(), callsAfterFirst);

    const daemonLoop = spawnSync('bash', ['-c', 'set +e; apply_once_src="$(sed \'/^case "\\${1:-}"/,$d\' "$SCRIPT_PATH")"; eval "$apply_once_src"; apply_once; apply_once'], {
      encoding: 'utf8',
      env: {...env, SCRIPT_PATH: script},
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
  /** Verify unwritable runtime dir during final marker cleanup never turns a committed swap into a failure. */
  t => {
    const runtimeDir = mkdtempSync(join(tmpdir(), 'ge-zero-ro-swap-'));
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(/** Restore writable permissions on temporary runtime dir before cleanup. */ () => {
      chmodSync(runtimeDir, 0o755);
      rmSync(runtimeDir, {recursive: true, force: true});
      zero.clean();
    });
    const hookSrc = [
      'apply_once_src="$(sed \'/^case /,$d\' "$SCRIPT_PATH")"',
      'eval "$apply_once_src"',
      'write_slot_state() { chmod 0555 "$RUNTIME_DIR"; printf \'green\\n\' >"$config_dir/active-slot"; printf \'GE_ZERO_BLUE_IMAGE=%s\\nGE_ZERO_GREEN_IMAGE=%s\\n\' "$4" "$3" >"$config_dir/.env"; }',
      'apply_once',
    ].join('\n');
    const res = spawnSync('bash', ['-c', hookSrc], {
      encoding: 'utf8',
      env: {
        ...process.env,
        PATH: `${zero.bin}:${process.env.PATH}`,
        GE_ZERO_CONFIG_DIR: zero.config,
        GE_ZERO_DATA_DIR: zero.dataDir,
        GE_ZERO_LOCK_FILE: join(runtimeDir, 'ge-zero-swap.lock'),
        GE_NFT_BIN: join(zero.bin, 'nft'),
        RUNTIME_DIR: runtimeDir,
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

test('container-writable data directory symlinks cannot redirect stale-standby crash marker writes',
  /** Verify swap_to_standby writes crash marker outside container-owned data_dir so symlinks there are never followed. */
  t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    const hostTarget = join(zero.directory, 'host-secret-target');
    writeFileSync(hostTarget, 'original-content\n');
    assert.equal(spawnSync('ln', ['-s', hostTarget, join(zero.dataDir, '.stale-standby.new')]).status, 0);
    const res = zero.run();
    assert.equal(res.status, 0, res.stderr);
    assert.equal(readFileSync(hostTarget, 'utf8'), 'original-content\n');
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
