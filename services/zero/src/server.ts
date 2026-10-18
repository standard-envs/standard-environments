import {createServer} from 'node:http';
import {Readable} from 'node:stream';
import {handleRequest} from './handler.ts';
import {queryServerPort} from './config.ts';

const authorizationURL = process.env.GE_ZERO_AUTHORIZE_URL;
if (!authorizationURL) throw new Error('GE_ZERO_AUTHORIZE_URL is required');
const server = createServer(async (incoming, outgoing) => {
  try {
    if (incoming.url === '/health' && incoming.method === 'GET') {
      outgoing.writeHead(200, {'Content-Type': 'application/json'}).end('{"status":"ok"}');
      return;
    }
    if (new URL(incoming.url ?? '/', 'http://localhost').pathname !== '/query') {outgoing.writeHead(404).end(); return;}
    const headers = new Headers();
    for (const [key, value] of Object.entries(incoming.headers)) {
      if (value) headers.set(key, Array.isArray(value) ? value.join(', ') : value);
    }
    const request = new Request(`http://localhost${incoming.url}`, {method: incoming.method, headers,
      body: incoming.method === 'GET' ? undefined : Readable.toWeb(incoming) as ReadableStream,
      duplex: 'half'} as RequestInit);
    const response = await handleRequest(request, authorizationURL);
    outgoing.writeHead(response.status, Object.fromEntries(response.headers));
    outgoing.end(Buffer.from(await response.arrayBuffer()));
  } catch (error) {
    console.error('Zero query request failed', error instanceof Error ? error.name : 'Error');
    outgoing.writeHead(400, {'Content-Type': 'application/json'}).end('{"error":"Invalid query request"}');
  }
});
server.listen(queryServerPort(), '127.0.0.1');
