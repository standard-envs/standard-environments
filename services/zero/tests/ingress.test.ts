import assert from 'node:assert/strict';
import {spawn, type ChildProcess} from 'node:child_process';
import {once} from 'node:events';
import {createServer, request} from 'node:http';
import type {AddressInfo} from 'node:net';
import test from 'node:test';
import {QUERY_PATH, zeroEnvironment} from '../src/config.ts';

/** Reserve an available local test port without changing the running pilot. */
async function availablePort(): Promise<number> {
  const server = createServer();
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const port = (server.address() as AddressInfo).port;
  await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
  return port;
}

/** Start the query server on a free port and wait for its first /health answer; the wait retries only while that call fails. */
async function startQueryServer(): Promise<{port: number; child: ChildProcess}> {
  const port = await availablePort();
  const child = spawn(process.execPath, ['--experimental-strip-types', 'src/server.ts'], {
    cwd: new URL('..', import.meta.url), stdio: 'ignore',
    // The upstream database is named but never reached: the server connects at its first list read.
    env: {...process.env, GE_ZERO_QUERY_PORT: String(port), GE_ZERO_AUTHORIZE_URL: 'http://127.0.0.1:1/never',
      GE_API_ZERO_SIGNING_SECRET: 'ingress-test-secret-of-32-bytes!', ZERO_UPSTREAM_DB: 'postgresql://127.0.0.1:1/never'},
  });
  for (let attempt = 0; ; attempt++) {
    if (await fetch(`http://127.0.0.1:${port}/health`).then(r => r.ok, () => false)) return {port, child};
    if (attempt >= 100) {
      await stopQueryServer(child);
      assert.fail('query server did not start');
    }
    await new Promise(resolve => setTimeout(resolve, 25));
  }
}

/** Stop a started query server and wait for it to exit; a child that already exited returns at once.
 *  Review note: this short docstring stays because Code rule 2 gives every function one. */
async function stopQueryServer(child: ChildProcess): Promise<void> {
  if (child.exitCode !== null || child.signalCode !== null) return;
  const exited = once(child, 'exit');
  child.kill('SIGTERM');
  await exited;
}

test('stopping a query server that already exited returns instead of waiting for an exit event', {timeout: 3000}, /** Stop a child that exited before the call, as a failed startup leaves it. */ async () => {
  const child = spawn(process.execPath, ['-e', '']);
  await once(child, 'exit');
  await stopQueryServer(child);
});

for (const [state, secret] of [['unset', undefined], ['31 bytes long', 'x'.repeat(31)]] as const) test(`the query server exits at startup when its signing secret is ${state}`, {timeout: 5000}, /** Start the real
 *  server without a usable secret; every other startup here uses one of exactly 32 bytes, the fewest accepted. */ async t => {
  const env: NodeJS.ProcessEnv = {...process.env, GE_ZERO_QUERY_PORT: String(await availablePort()), GE_ZERO_AUTHORIZE_URL: 'http://127.0.0.1:1/never',
    ZERO_UPSTREAM_DB: 'postgresql://127.0.0.1:1/never'};
  delete env.GE_API_ZERO_SIGNING_SECRET;
  if (secret) env.GE_API_ZERO_SIGNING_SECRET = secret;
  const child = spawn(process.execPath, ['--experimental-strip-types', 'src/server.ts'], {cwd: new URL('..', import.meta.url), stdio: ['ignore', 'ignore', 'pipe'], env});
  t.after(/** Stop a server that started when it should not have. */ () => stopQueryServer(child));
  let printed = '';
  child.stderr.on('data', /** Keep what the server printed. */ chunk => {printed += chunk;});
  const [code] = await once(child, 'exit');
  assert.notEqual(code, 0);
  assert.match(printed, /GE_API_ZERO_SIGNING_SECRET of at least 32 bytes is required/);
});

for (const [caller, headers] of [['a signed-in', {Authorization: 'Bearer arbitrary'}], ['a signed-out', {}]] as const) test(`Node ingress rejects ${caller} unfinished chunked upload before reading the entire body`, /** Write 320 KiB into a request that never ends, then read the status the server answers with. */ async () => {
  const {port, child} = await startQueryServer();
  let upload: ReturnType<typeof request> | undefined;
  try {
    const result = new Promise<number | undefined>((resolve, reject) => {
      upload = request(`http://127.0.0.1:${port}${QUERY_PATH}`, {method: 'POST', headers}, response => {
        response.resume();
        resolve(response.statusCode);
      });
      upload.on('error', reject);
      upload.setTimeout(1500, () => reject(new Error('server waited for the unbounded upload to end')));
      // Deliberately never end: a streaming bound must reply before the producer finishes.
      for (let chunk = 0; chunk < 5; chunk++) upload.write(Buffer.alloc(65536));
    });
    assert.equal(await result, 413);
  } finally {
    upload?.destroy();
    await stopQueryServer(child);
  }
});

test('the query server answers the query URL zero-cache is told to call, and 404s its mutate URL and a sibling path', /** Request the real server with the URLs `zeroEnvironment` builds, so a path renamed on one side only fails here. */ async () => {
  const {port, child} = await startQueryServer();
  try {
    const {ZERO_QUERY_URL: configured, ZERO_MUTATE_URL: mutate} = zeroEnvironment({}, '/data/operators', port);
    assert.ok(configured && mutate, 'zeroEnvironment sets no query or mutate URL');
    const served = await fetch(configured, {method: 'POST', body: '{}'});
    assert.notEqual(served.status, 404, `the query server does not serve ${configured}`);
    assert.equal((await fetch(mutate, {method: 'POST', body: '{}'})).status, 404);
    const sibling = await fetch(new URL(`${QUERY_PATH}/other`, configured), {method: 'POST', body: '{}'});
    assert.equal(sibling.status, 404);
  } finally {
    await stopQueryServer(child);
  }
});
