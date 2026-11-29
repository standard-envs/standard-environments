import {createServer} from 'node:http';
import postgres from 'postgres';
import {MAX_REQUEST_BYTES} from './body.ts';
import {handleRequest, type Access} from './handler.ts';
import {QUERY_PATH, queryServerPort} from './config.ts';
import {permissionsReader} from './permissions.ts';
import {signingSecret} from './token.ts';

const authorizationURL = process.env.GE_ZERO_AUTHORIZE_URL;
if (!authorizationURL) throw new Error('GE_ZERO_AUTHORIZE_URL is required');
const upstream = process.env.ZERO_UPSTREAM_DB;
if (!upstream) throw new Error('ZERO_UPSTREAM_DB is required');
// The database zero-cache replicates from, where the API's triggers keep each list; it connects at the first read.
const access: Access = {secret: signingSecret(), held: permissionsReader(postgres(upstream))};
/** Serve health checks and bounded query requests, each filtered to its viewer's stored permission list. */
const server = createServer(async (incoming, outgoing) => {
  try {
    if (incoming.url === '/health' && incoming.method === 'GET') {
      outgoing.writeHead(200, {'Content-Type': 'application/json'}).end('{"status":"ok"}');
      return;
    }
    if (new URL(incoming.url ?? '/', 'http://localhost').pathname !== QUERY_PATH) {outgoing.writeHead(404).end(); return;}
    const headers = new Headers();
    for (const [key, value] of Object.entries(incoming.headers)) {
      if (value) headers.set(key, Array.isArray(value) ? value.join(', ') : value);
    }
    const chunks: Buffer[] = [];
    let size = 0;
    let oversized = Number(incoming.headers['content-length']) > MAX_REQUEST_BYTES;
    if (!oversized) {
      // Returning from this iterator pauses the socket instead of destroying it before the 413.
      for await (const chunk of incoming.iterator({destroyOnReturn: false})) {
        size += chunk.length;
        if (size > MAX_REQUEST_BYTES) {oversized = true; break;}
        chunks.push(chunk);
      }
    }
    if (oversized) {
      outgoing.writeHead(413, {'Content-Type': 'application/json', Connection: 'close'});
      outgoing.end('{"error":"Request too large"}', () => incoming.destroy());
      return;
    }
    const request = new Request(`http://localhost${incoming.url}`, {method: incoming.method, headers,
      body: incoming.method === 'GET' || incoming.method === 'HEAD' ? undefined : Buffer.concat(chunks, size),
      duplex: 'half'} as RequestInit);
    const response = await handleRequest(request, authorizationURL, access);
    outgoing.writeHead(response.status, Object.fromEntries(response.headers));
    outgoing.end(Buffer.from(await response.arrayBuffer()));
  } catch (error) {
    console.error('Zero query request failed', error instanceof Error ? error.name : 'Error');
    outgoing.writeHead(400, {'Content-Type': 'application/json'}).end('{"error":"Invalid query request"}');
  }
});
server.listen(queryServerPort(), '127.0.0.1');
