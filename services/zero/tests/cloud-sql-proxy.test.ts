import assert from 'node:assert/strict';
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import {rm} from 'node:fs/promises';
import {connect, type Socket} from 'node:net';
import {join} from 'node:path';
import {Duplex} from 'node:stream';
import test from 'node:test';
import ts from '@typescript/typescript6';
import {AuthTypes, IpAddressTypes} from '@google-cloud/cloud-sql-connector';
import {serveCloudSql, serveConnector} from '../src/cloud-sql-proxy.ts';
import {cloudSqlEnvironment} from '../src/config.ts';
import {socketDirectory} from './socket-directory.ts';

/** A stand-in for one Cloud SQL socket that announces each chunk Zero sent through the proxy. */
function fakeUpstream(): Duplex {
  const upstream = new Duplex({
    /** Push nothing until a test does. */
    read() {},
    /** Accept the chunk and announce it. */
    write(chunk: Buffer, _encoding, done) {
      upstream.emit('received', chunk);
      done();
    },
  });
  return upstream;
}

/** The error a Unix socket reads when its peer exits with unread bytes. */
function reset(): NodeJS.ErrnoException {
  return Object.assign(new Error('read ECONNRESET'), {code: 'ECONNRESET', errno: -104, syscall: 'read'});
}

/** Start the proxy on a private socket with fake upstreams, failing the first open when asked. */
async function proxy(t: import('node:test').TestContext, failFirstOpen = false) {
  const directory = await socketDirectory();
  const path = join(directory, '.s.PGSQL.5432');
  const upstreams: Duplex[] = [];
  let served: Awaited<ReturnType<typeof serveCloudSql>> | undefined;
  t.after(/** Close the proxy and remove its socket folder. */ async () => {
    served?.close();
    await rm(directory, {recursive: true, force: true});
  });
  served = await serveCloudSql(path, /** Hand each connection its own fake, as the connector would. */ () => {
    if (upstreams.push(fakeUpstream()) === 1 && failFirstOpen) throw new Error('Invalid Cloud SQL Instance info');
    return upstreams.at(-1)!;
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

/** Check that a connection relays bytes both ways through its own upstream. */
async function relays(socket: Socket, upstream: Duplex): Promise<void> {
  const arrived = once(upstream, 'received', {signal: AbortSignal.timeout(1000)});
  socket.write('ping');
  assert.equal(String((await arrived)[0]), 'ping');
  const echoed = once(socket, 'data', {signal: AbortSignal.timeout(1000)});
  upstream.push('pong');
  assert.equal(String((await echoed)[0]), 'pong');
}

/** Resolve when `stream` closes, whether or not an error came first. */
function shut(stream: Duplex): Promise<unknown> {
  return new Promise(resolve => stream.once('close', resolve));
}

/** Open a pair, end it with `close`, and wait until the proxy has closed both its sides. */
async function endPair(path: string, served: Awaited<ReturnType<typeof serveCloudSql>>, upstreams: Duplex[],
  close: (socket: Socket, upstream: Duplex) => void): Promise<void> {
  const [socket, proxied] = await client(path, served);
  const upstream = upstreams.at(-1)!;
  const sides = Promise.all([shut(proxied), shut(upstream)]);
  close(socket, upstream);
  await sides;
  socket.destroy();
}

/** Whether launcher source serves Zero's socket through serveConnector and never the connector's own proxy. */
function servesThroughPipelineProxy(source: string): boolean {
  const tree = ts.createSourceFile('launcher.ts', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  let serves = false;
  let connectorProxy = false;
  /** Note each proxy call in the tree. */
  function visit(node: ts.Node): void {
    if (ts.isPropertyAccessExpression(node) && node.name.text === 'startLocalProxy') connectorProxy = true;
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === 'serveConnector') serves = true;
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return serves && !connectorProxy;
}

/** Whether launcher source quiets the proxy before it stops the Zero children, and closes it only after. */
function quietsBeforeStoppingChildren(source: string): boolean {
  const tree = ts.createSourceFile('launcher.ts', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TS);
  let quiet = -1;
  let children = -1;
  let close = -1;
  /** Note where each call first appears. */
  function visit(node: ts.Node): void {
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression) && node.expression.name.text === 'shuttingDown' && quiet < 0) quiet = node.getStart();
    if (ts.isCallExpression(node) && ts.isIdentifier(node.expression) && node.expression.text === 'stopChildren' && children < 0) children = node.getStart();
    if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression) && node.expression.name.text === 'close'
      && ts.isIdentifier(node.expression.expression) && node.expression.expression.text === 'proxy' && close < 0) close = node.getStart();
    ts.forEachChild(node, visit);
  }
  visit(tree);
  return quiet >= 0 && quiet < children && children < close;
}

test('a reset on a Zero connection ends only that connection and its Cloud SQL stream',
  /** Reset the proxy's Zero side, then check the next connection still relays. */ async t => {
  const {path, served, upstreams} = await proxy(t);
  const [first, proxied] = await client(path, served);
  // The proxy passes the reset to the Cloud SQL stream it ends; the Zero side just closes.
  const upstreamEnded = assert.rejects(once(upstreams[0]!, 'close', {signal: AbortSignal.timeout(1000)}), {code: 'ECONNRESET'});
  const clientClosed = once(first, 'close', {signal: AbortSignal.timeout(1000)});
  proxied.destroy(reset());
  await Promise.all([upstreamEnded, clientClosed]);
  assert.equal(upstreams[0]!.destroyed, true);
  const [second] = await client(path, served);
  t.after(/** Close the second client. */ () => second.destroy());
  await relays(second, upstreams[1]!);
});

test('a reset on the Cloud SQL stream closes its Zero connection without ending the launcher',
  /** Reset the Cloud SQL side, wait for its Zero client to close, then check the next connection relays. */ async t => {
  const {path, served, upstreams} = await proxy(t);
  const [socket] = await client(path, served);
  const closed = once(socket, 'close', {signal: AbortSignal.timeout(1000)});
  upstreams[0]!.destroy(reset());
  await closed;
  assert.equal(socket.destroyed, true);
  const [second] = await client(path, served);
  t.after(/** Close the second client. */ () => second.destroy());
  await relays(second, upstreams[1]!);
});

test('a Cloud SQL stream that cannot open closes only the Zero connection that asked for it',
  /** Fail the first open, then check the second connection relays. */ async t => {
  const {path, served, upstreams} = await proxy(t, true);
  const [first] = await client(path, served);
  await once(first, 'close', {signal: AbortSignal.timeout(1000)});
  const [second] = await client(path, served);
  t.after(/** Close the second client. */ () => second.destroy());
  await relays(second, upstreams[1]!);
});

test('closing the proxy ends its open connections without logging them as failures',
  /** Close with one pair open and count the error logs. */ async t => {
  const {path, served, upstreams} = await proxy(t);
  const [socket] = await client(path, served);
  const logged = t.mock.method(console, 'error', /** Record instead of printing. */ () => undefined);
  const closed = Promise.all([once(upstreams[0]!, 'close', {signal: AbortSignal.timeout(1000)}),
    once(socket, 'close', {signal: AbortSignal.timeout(1000)})]);
  served.close();
  await closed;
  assert.equal(logged.mock.callCount(), 0);
});

test('once shutdown starts, a reset is not reported and the other pairs stay open until close',
  /** Start shutdown, reset one pair, and check the log stays empty and the other pair relays. */ async t => {
  const {path, served, upstreams} = await proxy(t);
  const [first, proxied] = await client(path, served);
  const [second] = await client(path, served);
  t.after(/** Close the second client. */ () => second.destroy());
  const logged = t.mock.method(console, 'error', /** Record instead of printing. */ () => undefined);
  served.shuttingDown();
  const upstreamEnded = assert.rejects(once(upstreams[0]!, 'close', {signal: AbortSignal.timeout(1000)}), {code: 'ECONNRESET'});
  const clientClosed = once(first, 'close', {signal: AbortSignal.timeout(1000)});
  proxied.destroy(reset());
  await Promise.all([upstreamEnded, clientClosed]);
  assert.equal(logged.mock.callCount(), 0);
  await relays(second, upstreams[1]!);
});

test('a pair that closes without an error is not logged, and a reset still is', {timeout: 1000},
  /** End three pairs without an error, then reset a fourth, and read the error log. */ async t => {
  const {path, served, upstreams} = await proxy(t);
  const logged = t.mock.method(console, 'error', /** Record instead of printing. */ () => undefined);
  await endPair(path, served, upstreams, /** Zero destroys its socket. */ socket => socket.destroy());
  await endPair(path, served, upstreams, /** Zero ends its socket. */ socket => socket.end());
  await endPair(path, served, upstreams, /** Cloud SQL closes its stream. */ (_socket, upstream) => upstream.destroy());
  assert.equal(logged.mock.callCount(), 0);
  await endPair(path, served, upstreams, /** Cloud SQL resets its stream. */ (_socket, upstream) => upstream.destroy(reset()));
  assert.equal(logged.mock.callCount(), 1);
  assert.deepEqual(logged.mock.calls[0]!.arguments, ['cloud sql proxy: a connection ended: read ECONNRESET']);
});

/** A read can wait for a new Cloud SQL connection to open; logging each stream's open time beside a slow request shows whether that request waited for one. */
test('each Cloud SQL stream logs once how long its open took and how many pairs are open', async t => {
  const {path, served, upstreams} = await proxy(t);
  const logged = t.mock.method(console, 'log', () => {});
  const [first] = await client(path, served);
  const [second] = await client(path, served);
  t.after(/** Close both clients. */ () => {first.destroy(); second.destroy();});
  await new Promise(resolve => setTimeout(resolve, 30));
  for (const upstream of [upstreams[0]!, upstreams[1]!, upstreams[1]!]) upstream.emit('secureConnect');
  const lines = logged.mock.calls.map(call => call.arguments);
  assert.equal(lines.length, 2, 'a handshake is logged once per stream');
  for (const [line] of lines) assert.match(String(line), /^cloud sql proxy: stream open ms \d+, open pairs 2$/);
  // Review finding (the 25 ms floor and `open pairs 2` may flake) shown invalid: `client()` waits for the server's `connection` event,
  // whose first listener, the proxy's own callback, adds the pair to `open`; both clients close only after the test, and 40 repeated
  // runs passed every time.
  assert.ok(Number(/ms (\d+)/.exec(String(lines[0]![0]))![1]) >= 25, 'the 30 ms before the handshake is in its open time');
});

test('the launcher quiets the proxy before it stops the Zero children and closes it only after they exit',
  /** Check the launcher's call order and three out-of-order samples. */ () => {
  assert.equal(quietsBeforeStoppingChildren(readFileSync(new URL('../src/launcher.ts', import.meta.url), 'utf8')), true);
  assert.equal(quietsBeforeStoppingChildren('await stopChildren(children); proxy?.shuttingDown();'), false);
  assert.equal(quietsBeforeStoppingChildren('await stopChildren(children); proxy?.close();'), false);
  assert.equal(quietsBeforeStoppingChildren('proxy?.shuttingDown(); proxy?.close(); await stopChildren(children);'), false);
});

test('the connector wiring serves IAM streams on the socket the Zero children dial',
  /** Serve through a fake connector and relay one connection on the children's PGHOST/PGPORT socket. */ async t => {
    const directory = await socketDirectory();
    const asked: unknown[] = [];
    const upstreams: Duplex[] = [];
    const connector = {/** Record the options and hand out one fake stream per connection. */ async getOptions(options: unknown) {
      asked.push(options);
      return {stream: /** A new fake for each Zero connection. */ () => upstreams[upstreams.push(fakeUpstream()) - 1]!};
    }};
    let served: Awaited<ReturnType<typeof serveConnector>> | undefined;
    t.after(/** Close the proxy and remove its socket folder. */ async () => {
      served?.proxy.close();
      await rm(directory, {recursive: true, force: true});
    });
    served = await serveConnector(connector, 'project:region:instance', 'PRIVATE', directory);
    assert.deepEqual(asked, [{instanceConnectionName: 'project:region:instance', authType: AuthTypes.IAM, ipType: IpAddressTypes.PRIVATE}]);
    const children = cloudSqlEnvironment(directory, 'zero', 'ge');
    assert.equal(served.path, join(children.PGHOST!, `.s.PGSQL.${children.PGPORT}`));
    const [socket] = await client(served.path, served.proxy);
    t.after(/** Close the client. */ () => socket.destroy());
    await relays(socket, upstreams[0]!);
  });

test("the launcher serves its socket through serveConnector, never the connector's own proxy",
  /** Check the launcher source and two samples that use the connector's proxy. */ () => {
    // A launcher-level path check was asked for and declined (#3204): the fake-connector test above
    // ties serveConnector's path to cloudSqlEnvironment's PGHOST/PGPORT, and this check keeps the launcher on serveConnector.
    assert.equal(servesThroughPipelineProxy(readFileSync(new URL('../src/launcher.ts', import.meta.url), 'utf8')), true);
    assert.equal(servesThroughPipelineProxy('await connector.startLocalProxy({listenOptions: {path}});'), false);
    assert.equal(servesThroughPipelineProxy('await serveConnector(connector, i, t, dir); connector.startLocalProxy(opts);'), false);
  });
