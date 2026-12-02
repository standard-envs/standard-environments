import {once} from 'node:events';
import {createServer, type Server} from 'node:net';
import {pipeline, type Duplex} from 'node:stream';

/** The local Unix-socket server Zero dials, and how the launcher shuts it down. */
export type CloudSqlProxy = {server: Server; shuttingDown(): void; close(): void};

/** Serve each Zero connection on `path` over its own `connect()` Cloud SQL stream. */
export async function serveCloudSql(path: string, connect: () => Duplex): Promise<CloudSqlProxy> {
  const open = new Set<Duplex>();
  let closing = false;
  const server = createServer(/** Join one Zero connection to its own Cloud SQL stream. */ client => {
    let upstream: Duplex;
    try {
      upstream = connect();
    } catch (error) {
      client.destroy();
      console.error(`cloud sql proxy: could not open a Cloud SQL stream: ${(error as Error).message}`);
      return;
    }
    open.add(client).add(upstream);
    // The connector's pipe() pairing rethrew a peer's reset and ended the launcher (STA-233).
    pipeline(client, upstream, client, /** End only this pair, and say why. */ error => {
      open.delete(client);
      open.delete(upstream);
      if (error && !closing) console.error(`cloud sql proxy: a connection ended: ${error.message}`);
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
