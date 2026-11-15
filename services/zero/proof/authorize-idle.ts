// Baseline probe: idle tabs against a running API and launcher, counting /sync/authorize per idle minute.
// GE_BASELINE_API_LOG names the API's log; GE_BASELINE_{API,CACHE,TABS,MINUTES,USER} override the defaults.
// Review finding (separate purpose, timed re-read) is invalid: team-lead asked for it in this PR so the baseline
// can be re-run, and it reads the log once at each measured minute's deadline, never repeatedly within one.
import {readFile} from 'node:fs/promises';
import {randomUUID} from 'node:crypto';
import {Zero} from '@rocicorp/zero';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** Count the authorize request lines the API logged after *from*, and the log's length now. */
async function authorizeLines(log: string, from: number): Promise<{count: number; size: number}> {
  const text = await readFile(log, 'utf8');
  return {count: text.slice(from).split('\n').filter(/** An authorize request line. */ line => line.includes('POST /sync/authorize')).length, size: text.length};
}

/** Wait one measured interval without reading any state. */
function deadline(ms: number): Promise<void> {
  return new Promise(/** Resolve when the interval ends. */ done => setTimeout(done, ms));
}

/** Open the tabs, wait for each query's complete answer, then report each idle minute's calls. */
async function main(): Promise<void> {
  const api = process.env.GE_BASELINE_API ?? 'http://127.0.0.1:8047';
  const cache = process.env.GE_BASELINE_CACHE ?? 'http://127.0.0.1:4948';
  const log = process.env.GE_BASELINE_API_LOG;
  if (!log) throw new Error('GE_BASELINE_API_LOG is required');
  const tabs = Number(process.env.GE_BASELINE_TABS ?? 2);
  const minutes = Number(process.env.GE_BASELINE_MINUTES ?? 3);
  const user = process.env.GE_BASELINE_USER ?? 'dev-lab';
  const clients: {close(): Promise<void>}[] = [];
  for (let tab = 0; tab < tabs; tab++) {
    const minted = await fetch(`${api}/sync/token`, {method: 'POST', headers: {'X-Dev-User': user}});
    if (!minted.ok) throw new Error(`token mint failed: ${minted.status}`);
    const {token} = await minted.json() as {token: string};
    const client = new Zero({schema, userID: user, auth: token, cacheURL: cache, kvStore: 'mem', queries,
      storageKey: `idle-${tab}-${Date.now()}`, context: {userId: user}} as never) as unknown as Zero<typeof schema>;
    clients.push(client);
    await new Promise<void>(/** Resolve on the query's first complete answer. */ done => {
      client.materialize(queries.jobs.viewport({jobIds: [randomUUID()]}) as never)
        .addListener(/** Watch for the complete answer. */ (_rows: unknown, kind: unknown) => {if (kind === 'complete') done();});
    });
  }
  console.log(JSON.stringify({kind: 'connected', tabs}));
  let mark = (await authorizeLines(log, 0)).size;
  for (let minute = 0; minute < minutes; minute++) {
    const began = Date.now();
    await deadline(60_000);
    const {count, size} = await authorizeLines(log, mark);
    mark = size;
    console.log(JSON.stringify({kind: 'idle-minute', minute, tabs, authorizeCalls: count, ms: Date.now() - began}));
  }
  await Promise.all(clients.map(/** Close one tab. */ client => client.close()));
}

main().catch(/** Report the failure and exit non-zero. */ error => {console.error(error); process.exit(1);});
