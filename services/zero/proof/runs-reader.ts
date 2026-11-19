// PR 15 proof (never merged): one Zero client per account on the app's own schema and
// `runs.list`, printing each view change as a JSON line for scripts/eq15_runs_m4.py.
import {createInterface} from 'node:readline';
import {Zero} from '@rocicorp/zero';
import {schema} from '../src/schema.ts';
import {queries} from '../src/queries.ts';

const cacheURL = `http://127.0.0.1:${process.env.GE_EQ15_ZERO_PORT ?? 4991}`;
const clients: Zero<typeof schema>[] = [];
process.on('unhandledRejection', /** Report it; the driver's deadline fails the case. */ reason => console.error('unhandled rejection', reason));

/** Open *user*'s client with its sync *token*, as the web does, and print its runs on every change. */
function attach(user: string, token: string): void {
  const client = new Zero({schema, userID: user, context: {userId: user}, auth: token, cacheURL, kvStore: 'mem', storageKey: `eq15-${user}-${Date.now()}`});
  clients.push(client);
  client.materialize(queries.runs.list({})).addListener(/** One line per view: the account, wall clock ms, its run ids. */ rows => {
    console.log(JSON.stringify({user, at: Date.now(), ids: (rows as readonly {jobId: string}[]).map(row => row.jobId)}));
  });
}

for await (const line of createInterface({input: process.stdin})) {
  const [command, user, token] = line.trim().split(' ');
  if (command === 'attach') attach(user, token);
  if (command === 'quit') break;
}
await Promise.all(clients.map(client => client.close()));
