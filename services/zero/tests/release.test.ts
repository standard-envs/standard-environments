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
  */guest-attributes/ge/zero-release) test ! -f "$TEST_STATE/reports-broken" || exit 22; printf '%s\\n' "$*" >>"$TEST_STATE/reports" ;;
  *) exit 99 ;;
esac
`);
  writeFileSync(join(bin, 'docker'), `#!/usr/bin/env bash
printf '%s | %s\\n' "$*" "$(sed -n 's/^GE_ZERO_IMAGE=//p' "$GE_ZERO_CONFIG_DIR/.env")" >>"$TEST_STATE/docker-calls"
test -z "${dockerFailsOn ?? ''}" || { grep -q -- "$(sed -n 's/^GE_ZERO_IMAGE=//p' "$GE_ZERO_CONFIG_DIR/.env")" <<<"${dockerFailsOn ?? ''}" && [[ "$*" == *"up"* ]] && exit 1; }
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
    clean: () => rmSync(directory, {recursive: true, force: true})};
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
