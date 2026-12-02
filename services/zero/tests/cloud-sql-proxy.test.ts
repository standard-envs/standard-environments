import assert from 'node:assert/strict';
import {once} from 'node:events';
import {mkdtemp, rm} from 'node:fs/promises';
import {connect, type Socket} from 'node:net';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {Duplex} from 'node:stream';
import test from 'node:test';
import {serveCloudSql} from '../src/cloud-sql-proxy.ts';

/** A stand-in for one Cloud SQL socket that announces each chunk Zero sent through the proxy. */
function fakeUpstream(): Duplex {
  const upstream = new Duplex({read() {}, write(chunk: Buffer, _encoding, done) {
    upstream.emit('received', chunk);
    done();
  }});
  return upstream;
}

/** The error a Unix socket reads when its peer exits with unread bytes. */
function reset(): NodeJS.ErrnoException {
  return Object.assign(new Error('read ECONNRESET'), {code: 'ECONNRESET', errno: -104, syscall: 'read'});
}

/** Start the proxy on a private socket with fake upstreams, removed when the test ends. */
async function proxy(t: import('node:test').TestContext) {
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-proxy-'));
  const path = join(directory, '.s.PGSQL.5432');
  const upstreams: Duplex[] = [];
  const served = await serveCloudSql(path, /** Hand each connection its own fake. */ () => {
    const upstream = fakeUpstream();
    upstreams.push(upstream);
    return upstream;
  });
  t.after(async () => {
    served.close();
    await rm(directory, {recursive: true, force: true});
  });
  return {path, served, upstreams};
}

/** Open a client on the proxy's socket and wait for the proxy to accept it. */
async function client(path: string, served: Awaited<ReturnType<typeof serveCloudSql>>): Promise<[Socket, Socket]> {
  const accepted = once(served.server, 'connection', {signal: AbortSignal.timeout(1000)});
  const socket = connect(path);
  const [[proxied]] = await Promise.all([accepted, once(socket, 'connect', {signal: AbortSignal.timeout(1000)})]);
  return [socket, proxied as Socket];
}

test('a reset on a Zero connection ends only that connection and its Cloud SQL stream', async t => {
  const {path, served, upstreams} = await proxy(t);
  const [first, proxied] = await client(path, served);
  // The proxy passes the reset to the Cloud SQL stream it ends; the Zero side just closes.
  const upstreamEnded = assert.rejects(once(upstreams[0]!, 'close', {signal: AbortSignal.timeout(1000)}), {code: 'ECONNRESET'});
  const clientClosed = once(first, 'close', {signal: AbortSignal.timeout(1000)});
  proxied.destroy(reset());
  await Promise.all([upstreamEnded, clientClosed]);
  assert.equal(upstreams[0]!.destroyed, true);

  const [second] = await client(path, served);
  t.after(() => second.destroy());
  const arrived = once(upstreams[1]!, 'received', {signal: AbortSignal.timeout(1000)});
  second.write('ping');
  assert.equal(String((await arrived)[0]), 'ping');
  const echoed = once(second, 'data', {signal: AbortSignal.timeout(1000)});
  upstreams[1]!.push('pong');
  assert.equal(String((await echoed)[0]), 'pong');
});

test('a reset on the Cloud SQL stream closes its Zero connection without ending the launcher', async t => {
  const {path, served, upstreams} = await proxy(t);
  const [socket] = await client(path, served);
  const closed = once(socket, 'close', {signal: AbortSignal.timeout(1000)});
  upstreams[0]!.destroy(reset());
  await closed;
  assert.equal(socket.destroyed, true);
});

test('a Cloud SQL stream that cannot open closes only the Zero connection that asked for it', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-proxy-'));
  const upstreams: Duplex[] = [];
  const served = await serveCloudSql(join(directory, '.s.PGSQL.5432'), /** Fail the first open, as the connector does without instance info. */ () => {
    if (upstreams.push(fakeUpstream()) === 1) throw new Error('Invalid Cloud SQL Instance info');
    return upstreams.at(-1)!;
  });
  t.after(async () => {
    served.close();
    await rm(directory, {recursive: true, force: true});
  });
  const [first] = await client(join(directory, '.s.PGSQL.5432'), served);
  await once(first, 'close', {signal: AbortSignal.timeout(1000)});
  const [second] = await client(join(directory, '.s.PGSQL.5432'), served);
  t.after(() => second.destroy());
  const arrived = once(upstreams[1]!, 'received', {signal: AbortSignal.timeout(1000)});
  second.write('ping');
  assert.equal(String((await arrived)[0]), 'ping');
});
