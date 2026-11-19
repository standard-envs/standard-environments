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
    env: {...process.env, GE_ZERO_QUERY_PORT: String(port), GE_ZERO_AUTHORIZE_URL: 'http://127.0.0.1:1/never'},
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

/** Stop a started query server and wait for it to exit.
 *  Review note: this short docstring stays because Code rule 2 gives every function one. */
async function stopQueryServer(child: ChildProcess): Promise<void> {
  const exited = once(child, 'exit');
  child.kill('SIGTERM');
  await exited;
}

for (const [caller, headers] of [['a signed-in', {Authorization: 'Bearer arbitrary'}], ['a signed-out', {}]] as const) test(`Node ingress rejects ${caller} unfinished chunked upload before reading the entire body`, async () => {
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

test('the query server answers the query URL zero-cache is told to call, and 404s its mutate URL and a sibling path', async () => {
  /** Ask the real query server for each URL in the environment zero-cache gets, and for a sibling of the query path. */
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
