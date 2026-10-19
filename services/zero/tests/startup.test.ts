import assert from 'node:assert/strict';
import {chmodSync, existsSync, mkdtempSync, mkdirSync, readFileSync, rmSync, statSync, writeFileSync} from 'node:fs';
import {spawnSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

test('first boot installs a retrying service before attempting to retrieve an unpublished secret', () => {
  const startup = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
  assert.match(startup, /Restart=on-failure/);
  assert.match(startup, /StartLimitIntervalSec=0/);
  assert.match(startup, /ExecStartPre=.*mountpoint -q \/var\/lib\/ge-zero/);
  assert.match(startup, /ExecStart=\/usr\/local\/bin\/ge-zero-start/);
  assert.match(startup, /systemctl enable --now --no-block ge-zero.service/);
  assert.ok(!startup.includes('versions/latest:access'), 'secret access belongs in the retrying service');
});

test('a missing first secret version retries with a fresh token and starts after publication', () => {
  const directory = mkdtempSync(join(tmpdir(), 'ge-zero-start-'));
  const bin = join(directory, 'bin');
  const config = join(directory, 'config');
  mkdirSync(bin);
  mkdirSync(config);
  const curl = `#!/usr/bin/env bash
set -euo pipefail
for url in "$@"; do :; done
case "$url" in
  */project/project-id) echo test-project ;;
  */default/token)
    count=0
    if test -f "$TEST_STATE/tokens"; then count=$(cat "$TEST_STATE/tokens"); fi
    count=$((count + 1))
    echo "$count" >"$TEST_STATE/tokens"
    echo '{"access_token":"fresh-token-'"$count"'"}' ;;
  */attributes/ge-zero-env-secret) echo env ;;
  */attributes/ge-zero-registry) echo registry.example.test ;;
  */versions/latest:access)
    test -f "$TEST_STATE/published" || exit 22
    cat "$TEST_STATE/published" ;;
  *) exit 99 ;;
esac
`;
  const docker = `#!/usr/bin/env bash
set -euo pipefail
printf '%s\\n' "$*" >>"$TEST_STATE/docker-calls"
if test "$1" = login; then cat >"$TEST_STATE/login-token"; fi
`;
  writeFileSync(join(bin, 'curl'), curl);
  writeFileSync(join(bin, 'docker'), docker);
  chmodSync(join(bin, 'curl'), 0o700);
  chmodSync(join(bin, 'docker'), 0o700);
  const options = {encoding: 'utf8' as const, env: {...process.env, PATH: `${bin}:${process.env.PATH}`,
    GE_ZERO_CONFIG_DIR: config, TEST_STATE: directory}};
  const helper = new URL('../../../infra/zero/start.sh', import.meta.url);
  try {
    const missing = spawnSync('bash', [helper.pathname], options);
    assert.notEqual(missing.status, 0, missing.stderr);
    assert.equal(existsSync(join(config, 'zero.env')), false);
    assert.equal(existsSync(join(config, 'zero.env.new')), false);
    assert.equal(existsSync(join(directory, 'docker-calls')), false);
    const environment = 'ZERO_ADMIN_PASSWORD=fixture-only\n';
    writeFileSync(join(directory, 'published'), JSON.stringify({payload: {data: Buffer.from(environment).toString('base64')}}));
    const retry = spawnSync('bash', [helper.pathname], options);
    assert.equal(retry.status, 0, retry.stderr);
    assert.equal(readFileSync(join(config, 'zero.env'), 'utf8'), environment);
    assert.equal(statSync(join(config, 'zero.env')).mode & 0o777, 0o600);
    assert.equal(readFileSync(join(directory, 'tokens'), 'utf8').trim(), '2');
    assert.equal(readFileSync(join(directory, 'login-token'), 'utf8'), 'fresh-token-2');
    const calls = readFileSync(join(directory, 'docker-calls'), 'utf8');
    assert.match(calls, /compose .* pull/);
    assert.match(calls, /compose .* up --detach --wait/);
    rmSync(join(directory, 'published'));
    const unavailable = spawnSync('bash', [helper.pathname], options);
    assert.notEqual(unavailable.status, 0);
    assert.equal(readFileSync(join(config, 'zero.env'), 'utf8'), environment);
    assert.equal(existsSync(join(config, 'zero.env.new')), false);
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});
