import assert from 'node:assert/strict';
import {chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

const REGISTRY = 'us-east1-docker.pkg.dev/general-envs-poc-20260824/ge';
const OLD = `${REGISTRY}/zero@sha256:${'a'.repeat(64)}`;
const NEW = `${REGISTRY}/zero@sha256:${'b'.repeat(64)}`;
const script = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url).pathname;

/** A VM directory with stub curl and docker; `zero.json` is what Deploy wrote to the bucket (deploy.yml, Point the Zero VM). */
function vm(zeroJson: string | undefined, dockerFailsOn?: string) {
  const directory = mkdtempSync(join(tmpdir(), 'ge-zero-release-'));
  const bin = join(directory, 'bin');
  const config = join(directory, 'config');
  mkdirSync(bin);
  mkdirSync(config);
  writeFileSync(join(config, '.env'), `GE_ZERO_IMAGE=${OLD}\n`);
  // start.sh writes zero.env from the environment secret on first boot.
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
    # A PUT records the report and keeps its value; a read answers with the value kept.
    case " $* " in
      *" PUT "*) echo report >>"$TEST_STATE/order"; printf '%s\\n' "$*" >>"$TEST_STATE/reports"; prev=; for a in "$@"; do [ "$prev" = --data ] && printf '%s' "$a" >"$TEST_STATE/attribute"; prev="$a"; done ;;
      *) cat "$TEST_STATE/attribute" 2>/dev/null || exit 22 ;;
    esac ;;
  *) exit 99 ;;
esac
`);
  // The VM's disk: images holds what is pulled, container the image Compose last created a container on.
  writeFileSync(join(directory, 'images'), `${OLD}\n`);
  writeFileSync(join(directory, 'container'), `${OLD}\n`);
  // Compose takes the image from the environment before .env, and needs zero.env to start.
  // The stub models the disk: a pull needs room, an up needs its image, and prune -af keeps the container's image. Real Docker is not run.
  writeFileSync(join(bin, 'docker'), `#!/usr/bin/env bash
image="\${GE_ZERO_IMAGE:-$(sed -n 's/^GE_ZERO_IMAGE=//p' "$GE_ZERO_CONFIG_DIR/.env")}"
printf '%s | %s\\n' "$*" "$image" >>"$TEST_STATE/docker-calls"
verb=; for arg in "$@"; do case "$arg" in pull|up|logs|ps) verb="$arg" ;; esac; done; [ "$1 $2" = "image prune" ] && verb=prune
[ "$1 $2" = "image inspect" ] && { grep -qxF -- "$3" "$TEST_STATE/images"; exit; }
if [ -n "$verb" ] && [ "$verb" = "$(cat "$TEST_STATE/kill-on" 2>/dev/null)" ]; then rm -f "$TEST_STATE/kill-on"; kill -KILL "$PPID"; exit 1; fi
[ "$verb" = up ] && [ ! -s "$GE_ZERO_CONFIG_DIR/zero.env" ] && exit 1
images="$TEST_STATE/images"
case "$verb" in
  ps) cat "$TEST_STATE/container"; exit 0 ;;
  logs)
    # Compose reads the log of the container that exists now, whichever image the call names.
    echo "zero log of $(cat "$TEST_STATE/container")"; exit 0 ;;
  prune)
    echo prune >>"$TEST_STATE/order"
    test ! -f "$TEST_STATE/prune-fails" || exit 1
    force=; all=; for arg in "$@"; do case "$arg" in -af|-fa) force=1; all=1 ;; -f|--force) force=1 ;; -a|--all) all=1 ;; esac; done
    # Without -f Docker asks to confirm and a script has no terminal; without -a only dangling images go, and every image here is pulled by digest.
    [ -n "$force" ] || exit 1
    [ -n "$all" ] || exit 0
    grep -xF -- "$(cat "$TEST_STATE/container")" "$images" >"$images.new"; mv "$images.new" "$images"; exit 0 ;;
  pull)
    # A pull asks the registry even for an image already on the disk.
    test ! -f "$TEST_STATE/registry-down" || exit 1
    grep -qxF -- "$image" "$images" && exit 0
    limit="$(cat "$TEST_STATE/disk-images" 2>/dev/null)"
    if [ -n "$limit" ] && [ "$(wc -l <"$images" | tr -d ' ')" -ge "$limit" ]; then echo "failed to extract layer: no space left on device" >&2; exit 1; fi
    printf '%s\\n' "$image" >>"$images"; exit 0 ;;
  up)
    grep -qxF -- "$image" "$images" || { echo "No such image: $image" >&2; exit 1; }
    # An up that errors before it replaces the container.
    [ "$image" != "$(cat "$TEST_STATE/up-errors" 2>/dev/null)" ] || exit 1
    printf '%s\\n' "$image" >"$TEST_STATE/container"
    # One exit that Docker's restart policy recovers: this up fails, the next one succeeds.
    if [ "$image" = "$(cat "$TEST_STATE/exits-once" 2>/dev/null)" ]; then rm -f "$TEST_STATE/exits-once"; exit 1; fi ;;
esac
test -z "${dockerFailsOn ?? ''}" || { grep -q -- "$image" <<<"${dockerFailsOn ?? ''}" && [ "$verb" = up ] && exit 1; }
exit 0
`);
  chmodSync(join(bin, 'curl'), 0o700);
  chmodSync(join(bin, 'docker'), 0o700);
  /** One poll of the release script against this VM's stubs. */
  const run = () => spawnSync('bash', [script, '--once'], {encoding: 'utf8',
    env: {...process.env, PATH: `${bin}:${process.env.PATH}`, GE_ZERO_CONFIG_DIR: config, TEST_STATE: directory}});
  /** A file the stubs wrote, or '' when they wrote none. */
  const read = (file: string) => existsSync(join(directory, file)) ? readFileSync(join(directory, file), 'utf8') : '';
  return {run, env: () => readFileSync(join(config, '.env'), 'utf8'), calls: () => read('docker-calls'), reports: () => read('reports'),
    release: (body: string) => writeFileSync(join(directory, 'zero.json'), body),
    breakReports: () => writeFileSync(join(directory, 'reports-broken'), ''),
    curls: () => read('curl-calls'),
    withoutBootstrap: () => rmSync(join(config, 'zero.env')),
    bootstrap: () => writeFileSync(join(config, 'zero.env'), 'ZERO_UPSTREAM_DB=postgres://zero\n', {mode: 0o600}),
    killAt: (verb: string) => writeFileSync(join(directory, 'kill-on'), verb),
    /** Makes every pull fail, as an unreachable registry does. */
    registryDown: () => writeFileSync(join(directory, 'registry-down'), ''),
    /** Makes up fail for this image while the old container stays. */
    upErrors: (image: string) => writeFileSync(join(directory, 'up-errors'), `${image}\n`),
    /** Makes the first up of this image fail, as a container that exits once and comes back does. */
    exitOnce: (image: string) => writeFileSync(join(directory, 'exits-once'), `${image}\n`),
    /** Adds stale images and leaves the disk with no room for another. */
    fillDisk: (stale: number) => {
      const old = Array.from({length: stale}, (_, i) => `${REGISTRY}/zero@sha256:${String(i + 1).repeat(64)}`);
      writeFileSync(join(directory, 'images'), [OLD, ...old].map(image => `${image}\n`).join(''));
      writeFileSync(join(directory, 'disk-images'), String(stale + 1));
    },
    /** The images on disk, one per entry. */
    images: () => read('images').split('\n').filter(Boolean),
    /** The order in which prune and the report happened. */
    order: () => read('order').split('\n').filter(Boolean),
    /** Makes every prune call fail, as a Docker error would. */
    breakPrune: () => writeFileSync(join(directory, 'prune-fails'), ''),
    clean: () => rmSync(directory, {recursive: true, force: true})};
}

/** The Compose calls in order, each as its verb and the first letter of its image's digest. */
function composed(calls: string): string[] {
  return [...calls.matchAll(/^compose .*? (pull|up|logs)\b.* \| \S+@sha256:(\w)/gm)].map(
    /** One call as "verb digest". */ call => `${call[1]} ${call[2]}`);
}

test('a new digest in zero.json moves the VM to it and reports', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${NEW}\n`);
  assert.match(zero.calls(), /compose .* pull/);
  assert.match(zero.calls(), /compose .* up --detach --wait/);
  assert.match(zero.reports(), /running .*zero@sha256:b/);
});

test('the image already running calls nothing', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.calls(), '');
});

/** After a reboot, or a release that kept the digest, Deploy still waits on this report. */
test('the image already running is reported running when the VM has not said so', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.calls(), '');
  assert.match(zero.reports(), /--data running .*zero@sha256:a/);
});

/** A report on every 30-second poll would spend the VM's guest-attribute query quota. */
test('an image already reported running is not reported again on every poll', t => {
  const zero = vm(JSON.stringify({image: OLD, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.run();
  zero.run();
  assert.equal(zero.reports().split('\n').filter(Boolean).length, 1);
});

test('no zero.json yet, or one without a zero digest, keeps the running image', t => {
  // A digest from another registry, or one carrying a newline into .env, is never applied.
  for (const body of [undefined, JSON.stringify({image: 'ghcr.io/rocicorp/zero:latest'}), 'not json',
    JSON.stringify({image: `${NEW}\nGE_EXTRA=1`}),
    JSON.stringify({image: `evil.example.test/p/ge/zero@sha256:${'b'.repeat(64)}`}),
    JSON.stringify({image: `us-east1-docker.pkg.dev/another-project/ge/zero@sha256:${'b'.repeat(64)}`})]) {
    const zero = vm(body);
    t.after(zero.clean);
    assert.equal(zero.run().status, 0);
    assert.equal(zero.env(), `GE_ZERO_IMAGE=${OLD}\n`);
    assert.equal(zero.calls(), '');
  }
});

test('a new image that will not start is reported and the previous image comes back', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  assert.equal(zero.run().status, 0, 'a failed swap never fails the poller');
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${OLD}\n`);
  assert.match(zero.reports(), /could not start .*zero@sha256:b/);
  assert.match(zero.calls(), /up --detach --wait \| .*zero@sha256:a/);
});

/** 2026-12-01: one exit during a swap rolled back a good image. Deploy 46653189588. */
test('a new image that exits once and comes back is kept', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.exitOnce(NEW);
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${NEW}\n`);
  assert.match(zero.reports(), /--data running \S+zero@sha256:b/);
  assert.doesNotMatch(zero.reports(), /could not start/);
  assert.deepEqual(composed(zero.calls()), ['pull b', 'up b', 'logs b', 'up b']);
  assert.match(result.stderr, /^zero log of \S+zero@sha256:b/m);
});

/** The restore replaces the failed container, so its log is read first or never. */
test('a failed swap puts the failed container log in the journal before restoring', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  const result = zero.run();
  assert.match(result.stderr, /^zero log of \S+zero@sha256:b/m);
  assert.deepEqual(composed(zero.calls()), ['pull b', 'up b', 'logs b', 'up b', 'logs b', 'pull a', 'up a']);
  assert.match(zero.calls(), /compose .* logs --no-color zero /);
  assert.match(zero.reports(), /could not start .*; restored /);
});

/** A restore that fails is the second thing to diagnose, and the next swap deletes its log too. */
test('a restore that fails puts its container log in the journal too', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), `${NEW} ${OLD}`);
  t.after(zero.clean);
  assert.match(zero.run().stderr, /^zero log of \S+zero@sha256:a/m);
});

/** An `up` that errors early leaves the old container, whose log must not read as the new one's. */
test('the journal names the image the logged container runs', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.upErrors(NEW);
  assert.match(zero.run().stderr, /sha256:b{64} is not healthy; .*sha256:a{64}.*\nzero log of /);
});

/** The old container never changed, so an unreachable registry must not report Zero as down. */
test('an unreachable registry keeps the running image and says it was restored', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.registryDown();
  assert.equal(zero.run().status, 0);
  assert.match(zero.reports(), /could not start \S+sha256:b+; restored \S+sha256:a+/);
  assert.doesNotMatch(zero.reports(), /may be down/);
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${OLD}\n`);
  assert.deepEqual(composed(zero.calls()), ['pull b', 'pull a', 'up a']);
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

test('a restore that also fails is reported, not passed off as restored', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), `${NEW} ${OLD}`);
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.match(zero.reports(), /could not restore .*zero@sha256:a.*Zero may be down/);
  assert.doesNotMatch(zero.reports(), /; restored /);
});

test('a digest that would not start is not retried on every poll; the next release is', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.run();
  const afterFirst = zero.calls();
  assert.equal(zero.run().status, 0);
  assert.equal(zero.calls(), afterFirst, 'the healthy container is not stopped again for the same bad digest');
  zero.release(JSON.stringify({image: `${REGISTRY}/zero@sha256:${'c'.repeat(64)}`, commit: 'd'.repeat(40)}));
  zero.run();
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${REGISTRY}/zero@sha256:${'c'.repeat(64)}\n`);
});

/** Deploy holds the web on this report, so a transient failure must not wait for a newer merge. */
test('a Deploy rerun of the same release retries a digest that would not start', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}), NEW);
  t.after(zero.clean);
  zero.run();
  const afterFirst = zero.calls();
  zero.release(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a2'}));
  zero.run();
  assert.match(zero.calls().slice(afterFirst.length), /up --detach --wait \| .*zero@sha256:b/);
});

/** Review, #1203: a report from before this attempt must not release the web. */
test('the report names the attempt Deploy wrote, so Deploy waits for this attempt alone', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40), attempt: 'a1'}));
  t.after(zero.clean);
  assert.equal(zero.run().status, 0);
  assert.match(zero.reports(), /--data running \S+zero@sha256:b{64} attempt a1(\s|$)/);
});

/** A rerun that kept the digest is a new attempt Deploy waits on, with no restart. */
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
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${OLD}\n`);
  zero.bootstrap();
  zero.run();
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${NEW}\n`);
});

for (const verb of ['pull', 'up']) {
  test(`a poller killed at compose ${verb} leaves the digest unapplied, and the next poller applies it`, t => {
    const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
    t.after(zero.clean);
    zero.killAt(verb);
    assert.equal(zero.run().signal, 'SIGKILL');
    assert.equal(zero.env(), `GE_ZERO_IMAGE=${OLD}\n`);
    assert.equal(zero.run().status, 0);
    assert.equal(zero.env(), `GE_ZERO_IMAGE=${NEW}\n`);
    assert.match(zero.calls(), /up --detach --wait \| .*zero@sha256:b/);
  });
}

/** Regression: stale images fill the boot disk, and the next release's pull runs out of space. */
test('a full disk is freed before the pull, so the swap moves to the new image', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.fillDisk(3);
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${NEW}\n`);
  assert.match(zero.reports(), /running .*zero@sha256:b/);
});

/** Deploy waits on the report, so the second prune follows it and leaves the new image alone on disk. */
test('a good swap prunes before the pull and again after its report, leaving only the new image', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.fillDisk(3);
  assert.equal(zero.run().status, 0);
  assert.deepEqual(zero.order(), ['prune', 'report', 'prune']);
  assert.deepEqual(zero.images(), [NEW]);
});

/** A failed removal must not fail the swap Deploy is waiting on. */
test('a prune that fails is logged, and the swap still reports running', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}));
  t.after(zero.clean);
  zero.breakPrune();
  const result = zero.run();
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stderr, /image prune failed/);
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${NEW}\n`);
  assert.match(zero.reports(), /running .*zero@sha256:b/);
});

/** The old container is replaced by the new one, so only the order of the calls keeps the old image for the restore. */
test('a failed swap frees stale images before the pull but keeps the old image for the restore', t => {
  const zero = vm(JSON.stringify({image: NEW, commit: 'c'.repeat(40)}), NEW);
  t.after(zero.clean);
  zero.fillDisk(3);
  assert.equal(zero.run().status, 0);
  assert.equal(zero.env(), `GE_ZERO_IMAGE=${OLD}\n`);
  assert.match(zero.reports(), /could not start .*zero@sha256:b.*; restored .*zero@sha256:a/);
  assert.deepEqual(zero.images(), [OLD, NEW]);
  assert.deepEqual(zero.order(), ['prune', 'report']);
});

/** Prune runs once per swap tried, never on the 30-second poll itself. */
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
