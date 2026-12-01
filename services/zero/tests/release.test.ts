import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {NEW, OLD, REGISTRY, THIRD, composed, vm} from './release-helpers.ts';

test('a new digest swaps to standby, redirects 4848 atomically before reporting, then retires old slot', t => {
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

test('an active green slot swaps cleanly back to blue on 14848 and cleans green', t => {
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

test('first transition from legacy container starts green on 24848, installs redirect before retiring ge-zero-zero-1, and cleans legacy files', t => {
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

test('the image already running calls nothing', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.calls(), '');
});

test('the image already running is reported running when the VM has not said so', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.calls(), '');
  assert.match(zero.reports(), /--data running .*zero@sha256:a/);
});

test('an image already reported running is not reported again on every poll', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.run();
  zero.run();
  assert.equal(zero.reports().split('\n').filter(Boolean).length, 1);
});

test('no zero.json yet, or one without a zero digest, keeps the running image', t => {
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

test('a failed standby swap leaves the active slot, replica data, and nftables redirect untouched', t => {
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

test('a failed nft redirect tears down standby and leaves the old slot running without reporting running', t => {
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
test('a standby image that exits once and comes back finishes the swap', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.exitOnce(NEW);
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.activeSlot(), 'green');
  assert.equal(zero.activeImage(), NEW);
  assert.match(zero.reports(), /--data running \S+zero@sha256:b/);
  assert.doesNotMatch(zero.reports(), /could not start/);
  assert.deepEqual(composed(zero.calls()), ['pull b', 'up b', 'logs b', 'up b', 'stop a', 'rm a']);
  assert.match(result.stderr, /^zero log of \S+zero@sha256:b/m);
});

test('an up error on standby logs standby before teardown and keeps the active container untouched', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.upErrors(NEW);
  const result = zero.run();
  assert.match(result.stderr, /sha256:b{64} is not healthy; log of zero-green/);
  assert.deepEqual(zero.runningContainers(), {'zero-blue': OLD});
});

test('an unreachable registry leaves the active slot running without disturbing it', t => {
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

test('a status write that fails is logged, and the poll still succeeds', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.breakReports();
  const result = zero.run();
  assert.equal(result.status, 0);
  assert.match(result.stderr, /could not write guest attribute ge\/zero-release/);
});

test('a newer release retries a digest that failed before, even an identical one', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.run();
  const afterFirst = zero.calls();
  zero.release(JSON.stringify({image: NEW, commit: 'e'.repeat(40)}));
  zero.run();
  assert.notEqual(zero.calls(), afterFirst, 'the new release tries the digest again');
});

test('a digest that would not start is not retried on every poll; the next release is', t => {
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

test('a Deploy rerun of the same release retries a digest that would not start', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}), NEW);
  t.after(zero.clean);
  zero.run();
  const afterFirst = zero.calls();
  zero.release(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a2'}));
  zero.run();
  assert.match(zero.calls().slice(afterFirst.length), /up --detach --wait zero-green \| .*zero@sha256:b/);
});

test('the report names the attempt Deploy wrote, so Deploy waits for this attempt alone', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.match(zero.reports(), /--data running \S+zero@sha256:b{64} attempt a1(\s|$)/);
});

test('a kept digest is reported again for each new attempt', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'a1'}));
  t.after(zero.clean);
  zero.run();
  zero.release(JSON.stringify({image: OLD, commit: 'c'.repeat(40), attempt: 'a2'}));
  zero.run();
  assert.equal(zero.calls(), '');
  assert.match(zero.reports(), /--data running \S+zero@sha256:a{64} attempt a2(\s|$)/);
});

test('every request the poller makes has a time limit, so one hung call cannot stall it', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.run();
  const calls = zero.curls().trim().split('\n');
  assert.ok(calls.length >= 5, zero.curls());
  for (const call of calls) assert.match(call, /--max-time \d+/, call);
});

test('rerunning the startup script restarts a running poller, so a new poller takes effect', () => {
  const startup = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
  assert.match(startup, /systemctl restart --no-block ge-zero-release\.service/);
});

test('before the first bootstrap the poller waits instead of recording the digest as one that would not start', t => {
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
  test(`a poller killed at compose ${verb} leaves the digest unapplied, and the next poller applies it`, t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAt(verb);
    assert.equal(zero.run().signal, 'SIGKILL');
    assert.equal(zero.activeSlot(), 'blue');
    assert.equal(zero.activeImage(), OLD);
    assert.equal(zero.run().status, 0);
    assert.equal(zero.activeSlot(), 'green');
    assert.equal(zero.activeImage(), NEW);
    assert.match(zero.calls(), /up --detach --wait zero-green \| .*zero@sha256:b/);
  });
}

test('a full disk is freed before the pull, so the swap moves to the new image', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.fillDisk(3);
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.activeSlot(), 'green');
  assert.equal(zero.activeImage(), NEW);
  assert.match(zero.reports(), /running .*zero@sha256:b/);
});

test('a good swap prunes before pull and after retiring old slot, leaving only the new image', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.fillDisk(3);
  assert.equal(zero.run().status, 0);
  assert.deepEqual(zero.order(), ['prune', 'nft:24848', 'report', 'stop:zero-blue', 'rm:zero-blue', 'prune']);
  assert.deepEqual(zero.images(), [NEW]);
});

test('a prune that fails is logged, and the swap still reports running', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.breakPrune();
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stderr, /image prune failed/);
  assert.equal(zero.activeImage(), NEW);
  assert.match(zero.reports(), /running .*zero@sha256:b/);
});

test('a failed swap frees stale images before the pull and keeps the old image active', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.fillDisk(3);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.activeSlot(), 'blue');
  assert.equal(zero.activeImage(), OLD);
  assert.match(zero.reports(), /could not start .*zero@sha256:b.*; keeping .*zero@sha256:a/);
  assert.deepEqual(zero.images(), [OLD, NEW]);
  assert.deepEqual(zero.order(), ['prune', 'stop:zero-green', 'rm:zero-green', 'report']);
});

test('a poll that swaps nothing prunes nothing', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.run();
  zero.run();
  assert.equal(zero.order().filter(step => step === 'prune').length, 1, 'only the swap that was tried pruned');
  zero.release(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  zero.run();
  assert.equal(zero.order().filter(step => step === 'prune').length, 1, 'a digest that already failed prunes nothing');
});

