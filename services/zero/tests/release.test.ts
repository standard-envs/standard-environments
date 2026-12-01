import assert from 'node:assert/strict';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

const REGISTRY = 'us-east1-docker.pkg.dev/general-envs-poc-20260824/ge';
const OLD = `${REGISTRY}/zero@sha256:${'a'.repeat(64)}`;
const NEW = `${REGISTRY}/zero@sha256:${'b'.repeat(64)}`;
const THIRD = `${REGISTRY}/zero@sha256:${'c'.repeat(64)}`;
const script = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url).pathname;

type Slot = 'blue' | 'green' | 'legacy';

/** A VM directory with stub curl, docker, and nft; models blue/green slots and nftables redirect. */
function vm(zeroJson: string | undefined, dockerFailsOn?: string, initialSlot: Slot = 'blue') {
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

  writeFileSync(join(bin, 'curl'), `#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$TEST_STATE/curl-calls"
for url in "$@"; do :; done
case "$url" in
  */attributes/ge-zero-release-bucket) echo release-bucket ;;
  */attributes/ge-zero-registry) echo us-east1-docker.pkg.dev ;;
  */project/project-id) echo general-envs-poc-20260824 ;;
  */default/token) echo '{"access_token":"tok"}' ;;
  */o/zero.json?alt=media) test -f "$TEST_STATE/zero.json" || exit 22; cat "$TEST_STATE/zero.json" ;;
  */guest-attributes/ge/zero-release)
    test ! -f "$TEST_STATE/reports-broken" || exit 22
    case " $* " in
      *" PUT "*)
        echo report >>"$TEST_STATE/order"
        printf '%s\\n' "$*" >>"$TEST_STATE/reports"
        prev=; for a in "$@"; do [ "$prev" = --data ] && printf '%s' "$a" >"$TEST_STATE/attribute"; prev="$a"; done ;;
      *) cat "$TEST_STATE/attribute" 2>/dev/null || exit 22 ;;
    esac ;;
  *) exit 99 ;;
esac
`);

  writeFileSync(join(directory, 'images'), `${OLD}\n`);
  writeFileSync(join(bin, 'docker'), `#!/usr/bin/env bash
service=""
for arg in "$@"; do case "$arg" in zero-blue|zero-green|ge-zero-zero-1) service="$arg" ;; esac; done
case "$service" in
  zero-blue) image="\${GE_ZERO_BLUE_IMAGE:-}" ;;
  zero-green) image="\${GE_ZERO_GREEN_IMAGE:-}" ;;
  *) image="\${GE_ZERO_BLUE_IMAGE:-\${GE_ZERO_GREEN_IMAGE:-$OLD}}" ;;
esac
printf '%s | %s\\n' "$*" "$image" >>"$TEST_STATE/docker-calls"
verb=""; for arg in "$@"; do case "$arg" in pull|up|logs|ps|stop|rm) verb="$arg" ;; esac; done
[ "$1 $2" = "image prune" ] && verb=prune
[ "$1 $2" = "image inspect" ] && { grep -qxF -- "$3" "$TEST_STATE/images"; exit; }
if [ -n "$verb" ] && [ "$verb" = "$(cat "$TEST_STATE/kill-on" 2>/dev/null)" ]; then rm -f "$TEST_STATE/kill-on"; kill -KILL "$PPID"; exit 1; fi
[ "$verb" = up ] && [ ! -s "$GE_ZERO_CONFIG_DIR/zero.env" ] && exit 1
images="$TEST_STATE/images"
containers="$TEST_STATE/containers"
case "$verb" in
  ps) [ -f "$containers/$service" ] && cat "$containers/$service"; exit 0 ;;
  logs)
    [ -f "$containers/$service" ] && echo "zero log of $(cat "$containers/$service")" || echo "zero log of $service (not started)"
    exit 0 ;;
  stop|rm)
    echo "$verb:$service" >>"$TEST_STATE/order"
    rm -f "$containers/$service"; exit 0 ;;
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
    limit="$(cat "$TEST_STATE/disk-images" 2>/dev/null)"
    if [ -n "$limit" ] && [ "$(wc -l <"$images" | tr -d ' ')" -ge "$limit" ]; then echo "failed to extract layer: no space left on device" >&2; exit 1; fi
    printf '%s\\n' "$image" >>"$images"; exit 0 ;;
  up)
    grep -qxF -- "$image" "$images" || { echo "No such image: $image" >&2; exit 1; }
    [ "$image" != "$(cat "$TEST_STATE/up-errors" 2>/dev/null)" ] || exit 1
    printf '%s\\n' "$image" >"$containers/$service"
    if [ "$image" = "$(cat "$TEST_STATE/exits-once" 2>/dev/null)" ]; then rm -f "$TEST_STATE/exits-once"; exit 1; fi
    if [ -f "$TEST_STATE/next-lineage" ]; then mkdir -p "$GE_ZERO_DATA_DIR/litestream/$(cat "$TEST_STATE/next-lineage")"; fi ;;
esac
test -z "${dockerFailsOn ?? ''}" || { grep -q -- "$image" <<<"${dockerFailsOn ?? ''}" && [ "$verb" = up ] && exit 1; }
exit 0
`);

  writeFileSync(join(bin, 'nft'), `#!/usr/bin/env bash
rule="$(cat)"
test ! -f "$TEST_STATE/nft-fails" || { echo "nft failed" >&2; exit 1; }
port="$(sed -n 's/.*redirect to :\\([0-9]*\\).*/\\1/p' <<<"$rule" | head -n 1)"
echo "nft:$port" >>"$TEST_STATE/order"
printf '%s\\n' "$port" >"$TEST_STATE/nft-port"
printf '%s\\n' "$rule" >"$TEST_STATE/nft-rule"
`);

  for (const name of ['curl', 'docker', 'nft']) chmodSync(join(bin, name), 0o700);

  /** One poll of the release script against this VM's stubs. */
  const run = () => spawnSync('bash', [script, '--once'], {encoding: 'utf8',
    env: {...process.env, PATH: `${bin}:${process.env.PATH}`, GE_ZERO_CONFIG_DIR: config,
      GE_ZERO_DATA_DIR: dataDir, GE_NFT_BIN: join(bin, 'nft'), TEST_STATE: directory}});
  /** Read a stub state file, or '' when absent. */
  const read = (file: string) => existsSync(join(directory, file)) ? readFileSync(join(directory, file), 'utf8') : '';
  return {
    run,
    env: () => readFileSync(join(config, '.env'), 'utf8'),
    activeSlot: () => existsSync(join(config, 'active-slot')) ? readFileSync(join(config, 'active-slot'), 'utf8').trim() : 'legacy',
    activeImage: () => {
      const slot = existsSync(join(config, 'active-slot')) ? readFileSync(join(config, 'active-slot'), 'utf8').trim() : '';
      const key = slot === 'green' ? 'GE_ZERO_GREEN_IMAGE' : slot === 'blue' ? 'GE_ZERO_BLUE_IMAGE' : 'GE_ZERO_IMAGE';
      const match = readFileSync(join(config, '.env'), 'utf8').match(new RegExp(`^${key}=(.*)$`, 'm'));
      return match ? match[1] : '';
    },
    nftPort: () => read('nft-port').trim(),
    nftRule: () => read('nft-rule'),
    runningContainers: () => {
      const result: Record<string, string> = {};
      for (const name of ['zero-blue', 'zero-green', 'ge-zero-zero-1']) {
        const p = join(containers, name);
        if (existsSync(p)) result[name] = readFileSync(p, 'utf8').trim();
      }
      return result;
    },
    dataExists: (rel: string) => existsSync(join(dataDir, rel)),
    seedLineage: (name: string, active = false) => {
      mkdirSync(join(dataDir, 'litestream', name), {recursive: true});
      writeFileSync(join(dataDir, 'litestream', name, 'snapshot.ltx'), 'ltx');
      if (active) writeFileSync(join(config, 'active-lineage'), `${name}\n`);
    },
    nextLineage: (name: string) => writeFileSync(join(directory, 'next-lineage'), `${name}\n`),
    lockConfig: () => chmodSync(config, 0o555),
    unlockConfig: () => {
      if (existsSync(config)) chmodSync(config, 0o755);
    },
    lockLineage: (name: string) => chmodSync(join(dataDir, 'litestream', name), 0o555),
    unlockLineage: (name: string) => {
      const target = join(dataDir, 'litestream', name);
      if (existsSync(target)) chmodSync(target, 0o755);
    },
    calls: () => read('docker-calls'),
    reports: () => read('reports'),
    release: (body: string) => writeFileSync(join(directory, 'zero.json'), body),
    breakReports: () => writeFileSync(join(directory, 'reports-broken'), ''),
    breakNft: () => writeFileSync(join(directory, 'nft-fails'), ''),
    curls: () => read('curl-calls'),
    withoutBootstrap: () => rmSync(join(config, 'zero.env')),
    bootstrap: () => writeFileSync(join(config, 'zero.env'), 'ZERO_UPSTREAM_DB=postgres://zero\n', {mode: 0o600}),
    killAt: (verb: string) => writeFileSync(join(directory, 'kill-on'), verb),
    registryDown: () => writeFileSync(join(directory, 'registry-down'), ''),
    upErrors: (image: string) => writeFileSync(join(directory, 'up-errors'), `${image}\n`),
    exitOnce: (image: string) => writeFileSync(join(directory, 'exits-once'), `${image}\n`),
    fillDisk: (stale: number) => {
      const old = Array.from({length: stale}, (_, i) => `${REGISTRY}/zero@sha256:${String(i + 1).repeat(64)}`);
      writeFileSync(join(directory, 'images'), [OLD, ...old].map(image => `${image}\n`).join(''));
      writeFileSync(join(directory, 'disk-images'), String(stale + 1));
    },
    images: () => read('images').split('\n').filter(Boolean),
    order: () => read('order').split('\n').filter(Boolean),
    breakPrune: () => writeFileSync(join(directory, 'prune-fails'), ''),
    clean: () => rmSync(directory, {recursive: true, force: true}),
  };
}

/** Compose pull/up/logs/stop calls in order as "verb digest". */
function composed(calls: string): string[] {
  return [...calls.matchAll(/^compose .*? (pull|up|logs|stop|rm)\b.* \| \S+@sha256:(\w)/gm)].map(
    /** One call as "verb digest". */ call => `${call[1]} ${call[2]}`);
}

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

test('compose.yaml keeps distinct blue/green ports, shared local Litestream, and no grace override', () => {
  const compose = readFileSync(new URL('../../../infra/zero/compose.yaml', import.meta.url), 'utf8');
  assert.match(compose, /ZERO_PORT:\s*"14848"/);
  assert.match(compose, /ZERO_PORT:\s*"24848"/);
  assert.match(compose, /ZERO_CHANGE_STREAMER_PORT:\s*"14849"/);
  assert.match(compose, /ZERO_CHANGE_STREAMER_PORT:\s*"24849"/);
  assert.match(compose, /ZERO_LITESTREAM_PORT:\s*"14850"/);
  assert.match(compose, /ZERO_LITESTREAM_PORT:\s*"24850"/);
  assert.match(compose, /GE_ZERO_QUERY_PORT:\s*"14870"/);
  assert.match(compose, /GE_ZERO_QUERY_PORT:\s*"24870"/);
  assert.match(compose, /ZERO_REPLICA_FILE:\s*\/data\/blue\/replica\.db/);
  assert.match(compose, /ZERO_REPLICA_FILE:\s*\/data\/green\/replica\.db/);
  assert.match(compose, /ZERO_LITESTREAM_BACKUP_URL:\s*file:\/\/\/data\/litestream\//);
  assert.doesNotMatch(compose, /ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS/);
});

test('a healthy swap prunes old Litestream lineages, keeping active and just-retired ones', t => {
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

test('a failed Litestream lineage prune is logged and never fails the swap', t => {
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

test('a release with commit and no attempt does not shift commit into attempt', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.match(zero.reports(), new RegExp(`--data running ${REGISTRY}/zero@sha256:b{64}\\s+http:`, 'm'));
  assert.doesNotMatch(zero.reports(), /attempt/);
});

test('a state commit failure after nft redirect restores the old redirect and tears down standby', t => {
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

test('a failed standby does not delete a new lineage created by the running slot', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.seedLineage('lin-active-blue', true);
  zero.nextLineage('lin-rotated-by-active');
  assert.equal(zero.run().status, 0);
  assert.equal(zero.dataExists('litestream/lin-rotated-by-active'), true);
});

test('a swap creating zero new lineages skips pruning rather than guessing', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.seedLineage('lin-prev');
  zero.seedLineage('lin-active-blue', true);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.dataExists('litestream/lin-prev'), true);
});
