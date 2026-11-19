import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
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

for (const [caller, headers] of [['a signed-in', {Authorization: 'Bearer arbitrary'}], ['a signed-out', {}]] as const) test(`Node ingress rejects ${caller} unfinished chunked upload before reading the entire body`, async () => {
  const port = await availablePort();
  const child = spawn(process.execPath, ['--experimental-strip-types', 'src/server.ts'], {
    cwd: new URL('..', import.meta.url), stdio: 'ignore',
    env: {...process.env, GE_ZERO_QUERY_PORT: String(port), GE_ZERO_AUTHORIZE_URL: 'http://127.0.0.1:1/never'},
  });
  let upload: ReturnType<typeof request> | undefined;
  try {
    for (let attempt = 0; ; attempt++) {
      if (await fetch(`http://127.0.0.1:${port}/health`).then(r => r.ok, () => false)) break;
      assert.ok(attempt < 100, 'query server did not start');
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    const result = new Promise<number | undefined>((resolve, reject) => {
      upload = request(`http://127.0.0.1:${port}/query`, {method: 'POST', headers}, response => {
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
    const exited = once(child, 'exit');
    child.kill('SIGTERM');
    await exited;
  }
});

test('the query server answers the URL zero-cache is told to call and no sibling path', async () => {
  /** Ask the real query server for the configured URL and for a sibling path of it. */
  const port = await availablePort();
  const child = spawn(process.execPath, ['--experimental-strip-types', 'src/server.ts'], {
    cwd: new URL('..', import.meta.url), stdio: 'ignore',
    env: {...process.env, GE_ZERO_QUERY_PORT: String(port), GE_ZERO_AUTHORIZE_URL: 'http://127.0.0.1:1/never'},
  });
  try {
    for (let attempt = 0; ; attempt++) {
      if (await fetch(`http://127.0.0.1:${port}/health`).then(r => r.ok, () => false)) break;
      assert.ok(attempt < 100, 'query server did not start');
      await new Promise(resolve => setTimeout(resolve, 25));
    }
    const configured = zeroEnvironment({}, '/data/operators', port).ZERO_QUERY_URL!;
    const served = await fetch(configured, {method: 'POST', body: '{}'});
    assert.notEqual(served.status, 404, `the query server does not serve ${configured}`);
    const sibling = await fetch(new URL(`${QUERY_PATH}/other`, configured), {method: 'POST', body: '{}'});
    assert.equal(sibling.status, 404);
  } finally {
    const exited = once(child, 'exit');
    child.kill('SIGTERM');
    await exited;
  }
});
