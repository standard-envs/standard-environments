import assert from 'node:assert/strict';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {spawn, spawnSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

const REGISTRY = 'us-east1-docker.pkg.dev/general-envs-poc-20260824/ge';
const OLD = `${REGISTRY}/zero@sha256:${'a'.repeat(64)}`;
const NEW = `${REGISTRY}/zero@sha256:${'b'.repeat(64)}`;
const THIRD = `${REGISTRY}/zero@sha256:${'c'.repeat(64)}`;
const script = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url).pathname;

type Slot = 'blue' | 'green' | 'legacy';

/** Write the curl stub script used to emulate GCE metadata and GCS responses. */
function writeCurlStub(bin: string): void {
  writeFileSync(join(bin, 'curl'), `#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$TEST_STATE/curl-calls"
for url in "$@"; do :; done
case "$url" in
  */attributes/ge-zero-release-bucket) echo release-bucket ;;
  */attributes/ge-zero-registry) echo us-east1-docker.pkg.dev ;;
  */attributes/ge-zero-env-secret) echo env ;;
  */versions/latest:access) echo '{"payload":{"data":"WkVST19BRFBXPTFcbgo="}}' ;;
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
}

/** Write the docker stub script modeling compose slot containers, images, and failures. */
function writeDockerStub(bin: string, dockerFailsOn?: string): void {
  writeFileSync(join(bin, 'docker'), `#!/usr/bin/env bash
service=""
for arg in "$@"; do case "$arg" in zero-blue|zero-green|ge-zero-zero-1) service="$arg" ;; "name=^/ge-zero-zero-1$") service="ge-zero-zero-1" ;; esac; done
if [ "$1" = login ] && [ -f "$TEST_STATE/signal-login" ]; then
  echo "HOOK_LOGIN"
fi
case "$service" in
  zero-blue) image="\${GE_ZERO_BLUE_IMAGE:-\$(sed -n 's/^GE_ZERO_BLUE_IMAGE=//p' "\$GE_ZERO_CONFIG_DIR/.env" 2>/dev/null | head -n 1)}" ;;
  zero-green) image="\${GE_ZERO_GREEN_IMAGE:-\$(sed -n 's/^GE_ZERO_GREEN_IMAGE=//p' "\$GE_ZERO_CONFIG_DIR/.env" 2>/dev/null | head -n 1)}" ;;
  *) image="\${GE_ZERO_BLUE_IMAGE:-\${GE_ZERO_GREEN_IMAGE:-${OLD}}}" ;;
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
  ps)
    if [ -f "$containers/$service" ]; then
      img="$(cat "$containers/$service")"
      health="healthy"; [ -f "$TEST_STATE/unhealthy-$service" ] && health="unhealthy"
      case " $* " in
        *"Health"*) printf '%s|%s\\n' "$img" "$health" ;;
        *) printf '%s\\n' "$img" ;;
      esac
    fi
    exit 0 ;;
  logs)
    [ -f "$containers/$service" ] && echo "zero log of $(cat "$containers/$service")" || echo "zero log of $service (not started)"
    exit 0 ;;
  stop|rm)
    echo "$verb:$service" >>"$TEST_STATE/order"
    if [ -f "$TEST_STATE/stop-fails-$service" ]; then exit 1; fi
    if [ "$verb" = stop ] && [ -f "$TEST_STATE/symlink-litestream-on-stop" ]; then rm -rf "$GE_ZERO_DATA_DIR/litestream"; ln -s "$(cat "$TEST_STATE/symlink-litestream-on-stop")" "$GE_ZERO_DATA_DIR/litestream"; fi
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
    if [ -p "$TEST_STATE/up-gate-$service" ]; then
      echo "HOOK_UP_$service"
      read -r _ <"$TEST_STATE/up-gate-$service" || true
      rm -f "$TEST_STATE/up-gate-$service"
    fi
    printf '%s\\n' "$image" >"$containers/$service"
    if [ "$image" = "$(cat "$TEST_STATE/exits-once" 2>/dev/null)" ]; then rm -f "$TEST_STATE/exits-once"; exit 1; fi
    if [ -f "$TEST_STATE/next-lineage" ]; then mkdir -p "$GE_ZERO_DATA_DIR/litestream/$(cat "$TEST_STATE/next-lineage")"; fi ;;
esac
test -z "${dockerFailsOn ?? ''}" || { grep -q -- "$image" <<<"${dockerFailsOn ?? ''}" && [ "$verb" = up ] && exit 1; }
exit 0
`);
}

/** Write the nft stub script modeling atomic table updates, listing, and deletion. */
function writeNftStub(bin: string): void {
  writeFileSync(join(bin, 'nft'), `#!/usr/bin/env bash
if [ "\${1:-}" = list ]; then
  test -f "$TEST_STATE/nft-rule" || exit 1
  cat "$TEST_STATE/nft-rule"
  exit 0
fi
if [ "\${1:-}" = delete ]; then
  rm -f "$TEST_STATE/nft-rule" "$TEST_STATE/nft-port"
  exit 0
fi
rule="$(cat)"
test ! -f "$TEST_STATE/nft-fails" || { echo "nft failed" >&2; exit 1; }
port="$(sed -n 's/.*redirect to :\\([0-9]*\\).*/\\1/p' <<<"$rule" | head -n 1)"
if [ -f "$TEST_STATE/nft-fail-on-port-$port" ]; then echo "nft failed for $port" >&2; exit 1; fi
echo "nft:$port" >>"$TEST_STATE/order"
printf '%s\\n' "$port" >"$TEST_STATE/nft-port"
printf '%s\\n' "$rule" >"$TEST_STATE/nft-rule"
if [ -f "$TEST_STATE/kill-on-nft" ]; then rm -f "$TEST_STATE/kill-on-nft"; kill -KILL "$PPID"; exit 1; fi
`);
}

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
  writeFileSync(join(directory, 'images'), `${OLD}\n`);
  writeCurlStub(bin);
  writeDockerStub(bin, dockerFailsOn);
  writeNftStub(bin);

  for (const name of ['curl', 'docker', 'nft']) chmodSync(join(bin, name), 0o700);

  /** One poll of the release script against this VM's stubs. */
  const run = () => spawnSync('bash', [script, '--once'], {encoding: 'utf8',
    env: {...process.env, PATH: `${bin}:${process.env.PATH}`, GE_ZERO_CONFIG_DIR: config,
      GE_ZERO_DATA_DIR: dataDir, GE_NFT_BIN: join(bin, 'nft'), TEST_STATE: directory}});
  /** Read a stub state file, or '' when absent. */
  const read = (file: string) => existsSync(join(directory, file)) ? readFileSync(join(directory, file), 'utf8') : '';
  return {
    run,
    /** Return contents of config/.env. */
    env: () => readFileSync(join(config, '.env'), 'utf8'),
    /** Return trimmed active-slot name, or legacy when unset. */
    activeSlot: () => existsSync(join(config, 'active-slot')) ? readFileSync(join(config, 'active-slot'), 'utf8').trim() : 'legacy',
    /** Return the configured image digest for the active slot. */
    activeImage: () => {
      const slot = existsSync(join(config, 'active-slot')) ? readFileSync(join(config, 'active-slot'), 'utf8').trim() : '';
      const key = slot === 'green' ? 'GE_ZERO_GREEN_IMAGE' : slot === 'blue' ? 'GE_ZERO_BLUE_IMAGE' : 'GE_ZERO_IMAGE';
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
    /** Return true when a path exists inside the VM data directory. */
    dataExists: (rel: string) => existsSync(join(dataDir, rel)),
    /** Seed a Litestream lineage directory and optionally mark it active. */
    seedLineage: (name: string, active = false) => {
      mkdirSync(join(dataDir, 'litestream', name), {recursive: true});
      writeFileSync(join(dataDir, 'litestream', name, 'snapshot.ltx'), 'ltx');
      if (active) writeFileSync(join(config, 'active-lineage'), `${name}\n`);
    },
    /** Configure the docker stub to create a new lineage dir on the next up. */
    nextLineage: (name: string) => writeFileSync(join(directory, 'next-lineage'), `${name}\n`),
    /** Make config directory read-only to simulate a state commit failure. */
    lockConfig: () => chmodSync(config, 0o555),
    /** Restore writable permissions on config directory. */
    unlockConfig: () => {
      if (existsSync(config)) chmodSync(config, 0o755);
    },
    /** Make a Litestream lineage directory read-only to test prune failure handling. */
    lockLineage: (name: string) => chmodSync(join(dataDir, 'litestream', name), 0o555),
    /** Restore writable permissions on a Litestream lineage directory. */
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
    /** Configure the nft stub to SIGKILL the poller immediately after updating rules. */
    killAtNft: () => writeFileSync(join(directory, 'kill-on-nft'), ''),
    /** Configure the docker stub to fail stop/rm on a specific service container. */
    breakTeardown: (service: string) => writeFileSync(join(directory, `stop-fails-${service}`), ''),
    /** Fail nft redirect updates targeting a specific port. */
    failNftPort: (port: string) => writeFileSync(join(directory, `nft-fail-on-port-${port}`), ''),
    directory,
    bin,
    config,
    dataDir,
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

test('compose.yaml binds distinct blue and green ports, shared local Litestream, and no grace override',
  /** Verify each slot binds distinct ports and replica paths with no grace override. */
  () => {
  const compose = readFileSync(new URL('../../../infra/zero/compose.yaml', import.meta.url), 'utf8');
  const blueSection = compose.slice(compose.indexOf('  zero-blue:'), compose.indexOf('  zero-green:'));
  const greenSection = compose.slice(compose.indexOf('  zero-green:'));
  assert.match(blueSection, /ZERO_PORT:\s*"14848"/);
  assert.match(blueSection, /ZERO_CHANGE_STREAMER_PORT:\s*"14849"/);
  assert.match(blueSection, /ZERO_LITESTREAM_PORT:\s*"14850"/);
  assert.match(blueSection, /GE_ZERO_QUERY_PORT:\s*"14870"/);
  assert.match(blueSection, /ZERO_REPLICA_FILE:\s*\/data\/blue\/replica\.db/);
  assert.match(greenSection, /ZERO_PORT:\s*"24848"/);
  assert.match(greenSection, /ZERO_CHANGE_STREAMER_PORT:\s*"24849"/);
  assert.match(greenSection, /ZERO_LITESTREAM_PORT:\s*"24850"/);
  assert.match(greenSection, /GE_ZERO_QUERY_PORT:\s*"24870"/);
  assert.match(greenSection, /ZERO_REPLICA_FILE:\s*\/data\/green\/replica\.db/);
  assert.match(compose, /ZERO_LITESTREAM_BACKUP_URL:\s*file:\/\/\/data\/litestream\//);
  assert.doesNotMatch(compose, /ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS/);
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

/** Probe non-blocking exclusive lock acquisition on the shared swap lock file. */
function trySwapLock(lockFile: string): number | null {
  return spawnSync('python3', [
    '-c', 'import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)',
    lockFile,
  ]).status;
}

/** Wait until a child process emits a marker line on stdout, or fail if it exits early. */
function waitStdoutHook(proc: ReturnType<typeof spawn>, marker: string): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    let out = '';
    let err = '';
    proc.stdout?.on('data', chunk => {
      out += chunk.toString();
      if (out.includes(marker)) resolve();
    });
    proc.stderr?.on('data', chunk => { err += chunk.toString(); });
    proc.on('close', code => reject(new Error(`process exited (${code}) before ${marker}: ${err}`)));
  });
}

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
    const releaseProc = spawn('bash', [script, '--once'], {env});
    await waitStdoutHook(releaseProc, 'HOOK_UP_zero-green');
    assert.notEqual(trySwapLock(lockFile), 0, 'release poller must hold shared swap lock while updating standby');
    const startProc = spawn('bash', [startScript], {env});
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
    const env = {
      ...process.env,
      PATH: `${zero.bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: zero.config,
      GE_ZERO_DATA_DIR: zero.dataDir,
      GE_NFT_BIN: join(zero.bin, 'nft'),
      GE_ZERO_RELEASE_BIN: script,
      TEST_STATE: zero.directory,
    };
    const startProc = spawn('bash', [startScript], {env});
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
