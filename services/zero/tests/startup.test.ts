import assert from 'node:assert/strict';
import {createHash} from 'node:crypto';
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
  const dataDir = join(directory, 'data');
  mkdirSync(bin);
  mkdirSync(config);
  writeFileSync(join(config, '.env'), 'GE_ZERO_BLUE_IMAGE=img:v1\nGE_ZERO_GREEN_IMAGE=img:v1\n');
  writeFileSync(join(config, 'active-slot'), 'green\n');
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
  const nft = `#!/usr/bin/env bash
set -euo pipefail
cat >"$TEST_STATE/nft-rule"
`;
  writeFileSync(join(bin, 'curl'), curl);
  writeFileSync(join(bin, 'docker'), docker);
  writeFileSync(join(bin, 'nft'), nft);
  chmodSync(join(bin, 'curl'), 0o700);
  chmodSync(join(bin, 'docker'), 0o700);
  chmodSync(join(bin, 'nft'), 0o700);
  const helper = new URL('../../../infra/zero/start.sh', import.meta.url);
  const releaseScript = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url);
  const options = {encoding: 'utf8' as const, env: {...process.env, PATH: `${bin}:${process.env.PATH}`,
    GE_ZERO_CONFIG_DIR: config, GE_ZERO_DATA_DIR: dataDir, GE_NFT_BIN: join(bin, 'nft'),
    GE_ZERO_RELEASE_BIN: releaseScript.pathname, TEST_STATE: directory}};
  try {
    const missing = spawnSync('bash', [helper.pathname], options);
    assert.notEqual(missing.status, 0, missing.stderr);
    assert.equal(existsSync(join(config, 'zero.env')), false);
    assert.equal(existsSync(join(config, 'zero.env.new')), false);
    assert.equal(existsSync(join(directory, 'docker-calls')), false);
    assert.equal(existsSync(join(directory, 'nft-rule')), false);
    const environment = 'ZERO_ADMIN_PASSWORD=fixture-only\n';
    writeFileSync(join(directory, 'published'), JSON.stringify({payload: {data: Buffer.from(environment).toString('base64')}}));
    const retry = spawnSync('bash', [helper.pathname], options);
    assert.equal(retry.status, 0, retry.stderr);
    assert.equal(readFileSync(join(config, 'zero.env'), 'utf8'), environment);
    assert.equal(statSync(join(config, 'zero.env')).mode & 0o777, 0o600);
    assert.equal(readFileSync(join(directory, 'tokens'), 'utf8').trim(), '2');
    assert.equal(readFileSync(join(directory, 'login-token'), 'utf8'), 'fresh-token-2');
    const calls = readFileSync(join(directory, 'docker-calls'), 'utf8');
    assert.match(calls, /compose .* stop zero-blue/);
    assert.match(calls, /compose .* pull zero-green/);
    assert.match(calls, /compose .* up --detach --wait zero-green/);
    assert.match(readFileSync(join(directory, 'nft-rule'), 'utf8'), /tcp dport 4848 redirect to :24848/);
    assert.equal(existsSync(join(dataDir, 'green')), true);
    assert.equal(existsSync(join(dataDir, 'litestream')), true);
    rmSync(join(directory, 'published'));
    const unavailable = spawnSync('bash', [helper.pathname], options);
    assert.notEqual(unavailable.status, 0);
    assert.equal(readFileSync(join(config, 'zero.env'), 'utf8'), environment);
    assert.equal(existsSync(join(config, 'zero.env.new')), false);
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});

test('Docker trusts only the pinned signing key before adding its package source', () => {
  const directory = mkdtempSync(join(tmpdir(), 'ge-zero-key-'));
  const bin = join(directory, 'bin');
  const etc = join(directory, 'etc');
  mkdirSync(bin);
  mkdirSync(join(etc, 'apt', 'sources.list.d'), {recursive: true});
  const fixture = 'reviewed Docker signing key fixture\n';
  const digest = createHash('sha256').update(fixture).digest('hex');
  const source = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
  const install = source.slice(0, source.indexOf('install -d -m 0700 /etc/ge-zero'))
    .replaceAll('/etc/', `${etc}/`).replaceAll('1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570', digest);
  const script = join(directory, 'install.sh');
  writeFileSync(script, `command() { if test "$1" = -v && test "$2" = docker; then return 1; fi; builtin command "$@"; }\n${install}`);
  writeFileSync(join(bin, 'curl'), '#!/usr/bin/env bash\nset -eu\nwhile test "$1" != -o; do shift; done\nprintf "%s" "$TEST_KEY" >"$2"\n');
  writeFileSync(join(bin, 'apt-get'), '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$TEST_STATE/apt-calls"\n');
  writeFileSync(join(bin, 'sha256sum'), '#!/usr/bin/env bash\nexec shasum -a 256 "$@"\n');
  for (const name of ['curl', 'apt-get', 'sha256sum']) chmodSync(join(bin, name), 0o700);
  const env = {...process.env, PATH: `${bin}:${process.env.PATH}`, TEST_STATE: directory};
  try {
    const rejected = spawnSync('bash', [script], {encoding: 'utf8', env: {...env, TEST_KEY: 'replacement key'}});
    assert.notEqual(rejected.status, 0, 'a substituted key must fail before trusting packages');
    assert.equal(existsSync(join(etc, 'apt', 'sources.list.d', 'docker.list')), false);
    assert.equal(existsSync(join(directory, 'apt-calls')), false);
    const accepted = spawnSync('bash', [script], {encoding: 'utf8', env: {...env, TEST_KEY: fixture}});
    assert.equal(accepted.status, 0, accepted.stderr);
    assert.equal(readFileSync(join(etc, 'apt', 'keyrings', 'docker.asc'), 'utf8'), fixture);
    assert.match(readFileSync(join(directory, 'apt-calls'), 'utf8'), /install/);
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});

test('a reboot from legacy .env without active-slot retires ge-zero-zero-1 and legacy replica files',
  /** Verify first boot cleanly retires legacy ge-zero-zero-1 and its replica state. */
  () => {
  const directory = mkdtempSync(join(tmpdir(), 'ge-zero-legacy-boot-'));
  const bin = join(directory, 'bin');
  const config = join(directory, 'config');
  const dataDir = join(directory, 'data');
  mkdirSync(bin);
  mkdirSync(config);
  mkdirSync(dataDir);
  writeFileSync(join(config, '.env'), 'GE_ZERO_IMAGE=img:v1\n');
  writeFileSync(join(dataDir, 'replica.db'), 'legacy');
  writeFileSync(join(dataDir, 'replica.db-wal'), 'legacy-wal');
  writeFileSync(join(dataDir, 'published.fingerprint'), 'legacy-fp');
  const curl = `#!/usr/bin/env bash
set -euo pipefail
for url in "$@"; do :; done
case "$url" in
  */project/project-id) echo test-project ;;
  */default/token) echo '{"access_token":"tok"}' ;;
  */attributes/ge-zero-env-secret) echo env ;;
  */attributes/ge-zero-registry) echo registry.example.test ;;
  */versions/latest:access) echo '{"payload":{"data":"WkVST19BRFBXPTFcbgo="}}' ;;
  *) exit 99 ;;
esac
`;
  const docker = `#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$TEST_STATE/docker-calls"
`;
  const nft = `#!/usr/bin/env bash
cat >"$TEST_STATE/nft-rule"
`;
  writeFileSync(join(bin, 'curl'), curl);
  writeFileSync(join(bin, 'docker'), docker);
  writeFileSync(join(bin, 'nft'), nft);
  for (const name of ['curl', 'docker', 'nft']) chmodSync(join(bin, name), 0o700);
  const helper = new URL('../../../infra/zero/start.sh', import.meta.url);
  const releaseScript = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url);
  try {
    const res = spawnSync('bash', [helper.pathname], {encoding: 'utf8',
      env: {...process.env, PATH: `${bin}:${process.env.PATH}`, GE_ZERO_CONFIG_DIR: config,
        GE_ZERO_DATA_DIR: dataDir, GE_NFT_BIN: join(bin, 'nft'),
        GE_ZERO_RELEASE_BIN: releaseScript.pathname, TEST_STATE: directory}});
    assert.equal(res.status, 0, res.stderr);
    const calls = readFileSync(join(directory, 'docker-calls'), 'utf8');
    assert.match(calls, /^stop ge-zero-zero-1$/m);
    assert.match(calls, /^rm -f ge-zero-zero-1$/m);
    assert.match(calls, /compose .* up --detach --wait zero-blue/);
    assert.equal(existsSync(join(dataDir, 'replica.db')), false);
    assert.equal(existsSync(join(dataDir, 'replica.db-wal')), false);
    assert.equal(existsSync(join(dataDir, 'published.fingerprint')), false);
    assert.match(readFileSync(join(directory, 'nft-rule'), 'utf8'), /redirect to :14848/);
  } finally {
    rmSync(directory, {recursive: true, force: true});
  }
});

test('Docker restoration requires the persistent data mount on every boot', () => {
  const source = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
    assert.match(source, /\/etc\/fstab/);
    assert.match(source, /docker\.service\.d\/ge-zero-data\.conf/);
    assert.match(source, /RequiresMountsFor=\/var\/lib\/ge-zero/);
    assert.ok(source.indexOf('RequiresMountsFor=/var/lib/ge-zero') < source.indexOf('systemctl enable --now'));
  });

test('startup installs nftables even when Docker is already present',
  /** Verify upgrade path when command -v docker succeeds but nft is absent. */
  () => {
    const directory = mkdtempSync(join(tmpdir(), 'ge-zero-nft-install-'));
    const bin = join(directory, 'bin');
    mkdirSync(bin);
    const source = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
    // startup.sh also skips the install when /usr/sbin/nft exists, so point that check at a missing file.
    const install = source.slice(0, source.indexOf('install -d -m 0700 /etc/ge-zero')).replaceAll('/usr/sbin/nft', join(directory, 'nft'));
    const script = join(directory, 'install-nft.sh');
    writeFileSync(script, `command() { if test "$1" = -v && test "$2" = docker; then return 0; fi; if test "$1" = -v && test "$2" = nft; then return 1; fi; builtin command "$@"; }\n${install}`);
    writeFileSync(join(bin, 'apt-get'), '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$TEST_STATE/apt-calls"\n');
    chmodSync(join(bin, 'apt-get'), 0o700);
    try {
      const res = spawnSync('bash', [script], {
        encoding: 'utf8',
        env: {...process.env, PATH: `${bin}:${process.env.PATH}`, TEST_STATE: directory},
      });
      assert.equal(res.status, 0, res.stderr);
      const calls = readFileSync(join(directory, 'apt-calls'), 'utf8');
      assert.match(calls, /^install -y --no-install-recommends nftables$/m);
      assert.doesNotMatch(calls, /docker-ce/);
    } finally {
      rmSync(directory, {recursive: true, force: true});
    }
  });

test('first boot seeds GE_ZERO_BLUE_IMAGE, GE_ZERO_GREEN_IMAGE, and active-slot=blue for start.sh',
  /** Verify startup.sh first-boot block writes blue/green state before starting Zero. */
  () => {
    const directory = mkdtempSync(join(tmpdir(), 'ge-zero-first-boot-'));
    const bin = join(directory, 'bin');
    const config = join(directory, 'config');
    const dataDir = join(directory, 'data');
    mkdirSync(bin);
    mkdirSync(config);
    mkdirSync(dataDir);
    const source = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
    const initStart = source.indexOf('# The metadata image is only the first-boot default');
    const initEnd = source.indexOf('metadata ge-zero-release');
    const initSnippet = source.slice(initStart, initEnd).replaceAll('/etc/ge-zero', config);
    const initScript = join(directory, 'init.sh');
    writeFileSync(initScript, `set -euo pipefail\nmetadata() {\n  curl -fsS -H 'Metadata-Flavor: Google' "http://metadata.google.internal/computeMetadata/v1/instance/attributes/$1"\n}\n${initSnippet}`);
    writeFileSync(join(bin, 'curl'), `#!/usr/bin/env bash
for url in "$@"; do :; done
case "$url" in
  */project/project-id) echo test-project ;;
  */default/token) echo '{"access_token":"tok"}' ;;
  */attributes/ge-zero-image) echo 'us-east1-docker.pkg.dev/p/ge/zero@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa' ;;
  */attributes/ge-zero-env-secret) echo env ;;
  */attributes/ge-zero-registry) echo us-east1-docker.pkg.dev ;;
  */versions/latest:access) echo '{"payload":{"data":"WkVST19BRFBXPTFcbgo="}}' ;;
  *) exit 99 ;;
esac
`);
    writeFileSync(join(bin, 'docker'), '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$TEST_STATE/docker-calls"\n');
    writeFileSync(join(bin, 'nft'), '#!/usr/bin/env bash\ncat >"$TEST_STATE/nft-rule"\n');
    for (const name of ['curl', 'docker', 'nft']) chmodSync(join(bin, name), 0o700);
    const startHelper = new URL('../../../infra/zero/start.sh', import.meta.url);
    const releaseScript = new URL('../../../infra/zero/ge-zero-release.sh', import.meta.url);
    const env = {
      ...process.env,
      PATH: `${bin}:${process.env.PATH}`,
      GE_ZERO_CONFIG_DIR: config,
      GE_ZERO_DATA_DIR: dataDir,
      GE_NFT_BIN: join(bin, 'nft'),
      GE_ZERO_RELEASE_BIN: releaseScript.pathname,
      TEST_STATE: directory,
    };
    try {
      const initRes = spawnSync('bash', [initScript], {encoding: 'utf8', env});
      assert.equal(initRes.status, 0, initRes.stderr);
      assert.equal(readFileSync(join(config, 'active-slot'), 'utf8').trim(), 'blue');
      const envText = readFileSync(join(config, '.env'), 'utf8');
      assert.match(envText, /^GE_ZERO_BLUE_IMAGE=us-east1-docker\.pkg\.dev\/p\/ge\/zero@sha256:a{64}$/m);
      assert.match(envText, /^GE_ZERO_GREEN_IMAGE=us-east1-docker\.pkg\.dev\/p\/ge\/zero@sha256:a{64}$/m);
      const startRes = spawnSync('bash', [startHelper.pathname], {encoding: 'utf8', env});
      assert.equal(startRes.status, 0, startRes.stderr);
      assert.match(readFileSync(join(directory, 'docker-calls'), 'utf8'), /compose .* up --detach --wait zero-blue/);
      assert.match(readFileSync(join(directory, 'nft-rule'), 'utf8'), /redirect to :14848/);
    } finally {
      rmSync(directory, {recursive: true, force: true});
    }
  });

test('startup installs scripts atomically, locks active poller restart, handles inactive boot, and stamps ge/startup-hash',
  /** Verify startup.sh atomic writes, swap-locked install/restart, inactive --no-block path, and stamp. */
  () => {
    const directory = mkdtempSync(join(tmpdir(), 'ge-zero-startup-hash-'));
    const bin = join(directory, 'bin');
    const etcDir = join(directory, 'etc-ge-zero');
    const localBin = join(directory, 'local-bin');
    const unitDir = join(directory, 'systemd');
    mkdirSync(bin);
    mkdirSync(etcDir);
    mkdirSync(localBin);
    mkdirSync(unitDir);
    writeFileSync(join(etcDir, '.env'), 'GE_ZERO_BLUE_IMAGE=img:v1\nGE_ZERO_GREEN_IMAGE=img:v1\n');
    const source = readFileSync(new URL('../../../infra/zero/startup.sh', import.meta.url), 'utf8');
    const lockHelper = source.slice(source.indexOf('acquire_lock()'), source.indexOf('# Serialize concurrent boot'));
    const tail = source
      .slice(source.indexOf('startup_hash='))
      .replaceAll('/etc/ge-zero', etcDir)
      .replaceAll('/usr/local/bin', localBin)
      .replaceAll('/etc/systemd/system', unitDir);
    const runner = join(directory, 'tail.sh');
    writeFileSync(
      runner,
      `#!/usr/bin/env bash\nset -euo pipefail\nreadonly md="http://metadata.test"\nreadonly swap_lock="$TEST_STATE/swap.lock"\n${lockHelper}\nmetadata() { curl -fsS -H 'Metadata-Flavor: Google' "$md/instance/attributes/$1"; }\n${tail}`,
    );
    const expectedHash = 'f'.repeat(64);
    writeFileSync(join(bin, 'curl'), `#!/usr/bin/env bash
set -euo pipefail
for url in "$@"; do :; done
case "$url" in
  */attributes/ge-startup-hash) echo '${expectedHash}' ;;
  */attributes/ge-zero-compose)
    python3 -c 'import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)' "$TEST_STATE/swap.lock" 2>/dev/null \
      && echo unlocked >"$TEST_STATE/compose-lock" || echo locked >"$TEST_STATE/compose-lock"
    echo 'services: {}' ;;
  */attributes/ge-zero-release)
    test ! -f "$TEST_STATE/fail-release" || exit 22
    echo '#!/usr/bin/env bash' ;;
  */attributes/ge-zero-start) echo '#!/usr/bin/env bash' ;;
  */guest-attributes/ge/startup-hash)
    prev=; for a in "$@"; do [ "$prev" = --data ] && printf '%s' "$a" >"$TEST_STATE/stamped"; prev="$a"; done ;;
  *) exit 99 ;;
esac
`);
    writeFileSync(join(bin, 'systemctl'), `#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$TEST_STATE/systemctl-calls"
if [ "$1" = is-active ] && [ -f "$TEST_STATE/inactive" ]; then exit 3; fi
if [ "$1" = restart ] && [ "$2" = ge-zero-release.service ]; then
  python3 -c 'import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)' "$TEST_STATE/swap.lock" 2>/dev/null \
    && echo unlocked >"$TEST_STATE/restart-lock" || echo locked >"$TEST_STATE/restart-lock"
fi
exit 0
`);
    for (const name of ['curl', 'systemctl']) chmodSync(join(bin, name), 0o700);
    const env = {...process.env, PATH: `${bin}:${process.env.PATH}`, TEST_STATE: directory};
    try {
      const ok = spawnSync('bash', [runner], {encoding: 'utf8', env});
      assert.equal(ok.status, 0, ok.stderr);
      assert.equal(readFileSync(join(directory, 'stamped'), 'utf8'), expectedHash);
      assert.equal(readFileSync(join(directory, 'compose-lock'), 'utf8').trim(), 'locked');
      assert.equal(readFileSync(join(directory, 'restart-lock'), 'utf8').trim(), 'locked');
      const released = spawnSync('python3', [
        '-c',
        'import fcntl, os, sys; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR); fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)',
        join(directory, 'swap.lock'),
      ]);
      assert.equal(released.status, 0, 'swap lock must be released after startup exits');
      assert.match(readFileSync(join(directory, 'systemctl-calls'), 'utf8'), /^restart ge-zero-release\.service$/m);
      assert.equal(existsSync(join(localBin, 'ge-zero-release.new')), false);
      rmSync(join(directory, 'systemctl-calls'));
      rmSync(join(directory, 'stamped'));
      writeFileSync(join(directory, 'inactive'), '');
      const inactive = spawnSync('bash', [runner], {encoding: 'utf8', env});
      assert.equal(inactive.status, 0, inactive.stderr);
      assert.equal(readFileSync(join(directory, 'compose-lock'), 'utf8').trim(), 'unlocked');
      assert.match(readFileSync(join(directory, 'systemctl-calls'), 'utf8'), /^restart --no-block ge-zero-release\.service$/m);
      assert.equal(readFileSync(join(directory, 'stamped'), 'utf8'), expectedHash);
      rmSync(join(directory, 'inactive'));
      rmSync(join(directory, 'stamped'));
      writeFileSync(join(directory, 'fail-release'), '');
      const failed = spawnSync('bash', [runner], {encoding: 'utf8', env});
      assert.notEqual(failed.status, 0);
      assert.equal(existsSync(join(directory, 'stamped')), false);
      assert.equal(existsSync(join(localBin, 'ge-zero-release.new')), false);
      assert.match(readFileSync(join(localBin, 'ge-zero-release'), 'utf8'), /^#!\/usr\/bin\/env bash/);
    } finally {
      rmSync(directory, {recursive: true, force: true});
    }
  });
