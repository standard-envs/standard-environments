import {once} from 'node:events';
import {createServer, type Server} from 'node:net';
import {join} from 'node:path';
import {pipeline, type Duplex} from 'node:stream';
import {AuthTypes, IpAddressTypes} from '@google-cloud/cloud-sql-connector';

/** The local Unix-socket server Zero dials, and how the launcher shuts it down. */
export type CloudSqlProxy = {server: Server; shuttingDown(): void; close(): void};

/** The one connector call the proxy needs, which `Connector` and a test's fake both provide. */
export type StreamSource = {
  getOptions(options: {instanceConnectionName: string; authType: AuthTypes; ipType: IpAddressTypes}): Promise<{stream: () => Duplex}>;
};

/** Serve the `.s.PGSQL.5432` socket in `socketDir` over IAM streams to `instance`, and return its path. */
export async function serveConnector(connector: StreamSource, instance: string, ipType: keyof typeof IpAddressTypes,
  socketDir: string): Promise<{proxy: CloudSqlProxy; path: string}> {
  const {stream} = await connector.getOptions({instanceConnectionName: instance, authType: AuthTypes.IAM, ipType: IpAddressTypes[ipType]});
  const path = join(socketDir, '.s.PGSQL.5432');
  return {proxy: await serveCloudSql(path, stream), path};
}

/** Serve each Zero connection on `path` over its own `connect()` Cloud SQL stream. */
export async function serveCloudSql(path: string, connect: () => Duplex): Promise<CloudSqlProxy> {
  const open = new Set<Duplex>();
  let closing = false;
  const server = createServer(/** Join one Zero connection to its own Cloud SQL stream. */ client => {
    const accepted = performance.now();
    let upstream: Duplex;
    try {
      upstream = connect();
    } catch (error) {
      client.destroy();
      console.error(`cloud sql proxy: could not open a Cloud SQL stream: ${(error as Error).message}`);
      return;
    }
    open.add(client).add(upstream);
    // Review finding (the stream may never emit `secureConnect`) shown invalid: connector 1.13.0's `createDirectSocket` returns the socket
    // from `tls.connect` and itself listens for that socket's `secureConnect`, which fires once the TLS stream to Cloud SQL is open.
    upstream.once('secureConnect', /** Log how long the stream took to open and how many pairs are open, with no address or account. */ () =>
      console.log(`cloud sql proxy: stream open ms ${Math.round(performance.now() - accepted)}, open pairs ${open.size / 2}`));
    // The connector's pipe() pairing rethrew a peer's reset and ended the launcher (STA-233).
    // A peer closing without an error is a routine end, which pipeline reports as premature (STA-247).
    pipeline(client, upstream, client, /** End only this pair, and say why. */ error => {
      open.delete(client);
      open.delete(upstream);
      // Review finding (STA-247 pre-push, an error-free Cloud SQL close goes unlogged) stands: connector
      // 1.13.0 destroys a stream it handed out without an error only in Connector.close(), at shutdown;
      // Cloud SQL's own closes arrive as an error, still logged, or as a clean end, which never logged.
      if (error && !closing && error.code !== 'ERR_STREAM_PREMATURE_CLOSE') {
        console.error(`cloud sql proxy: a connection ended: ${error.message}`);
      }
    });
  });
  server.listen(path);
  await once(server, 'listening');
  server.on('error', /** Keep the connector's log-only handling of a later server error. */ error => console.error(error));
  return {server, /** Stop reporting ended pairs, which the children's own shutdown resets; pairs stay open. */ shuttingDown() {
    closing = true;
  }, /** Stop accepting and end every open pair; a shutdown is not reported as a failure. */ close() {
    closing = true;
    server.close();
    for (const stream of open) stream.destroy();
  }};
}
