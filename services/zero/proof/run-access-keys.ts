// PR 15 proof (never merged): Runs read through replicated viewer keys, so a revoke
// reaches an open client as a row change while both access intervals sit at 3600 s.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createServer} from 'node:http';
import {mkdir, open, rm} from 'node:fs/promises';
import {join} from 'node:path';
import {homedir} from 'node:os';
import {once} from 'node:events';
import {createBuilder, createSchema, defineQueriesWithType, defineQueryWithType, mustGetQuery, number, relationships, string, table, Zero} from '@rocicorp/zero';
// Zero 1.11.5's client refuses `not(exists())` (rocicorp issue 3438), so a hold hides a run by
// deleting its keys in the narrowing commit; the hold row stays upstream only, as the pass's marker.
import {handleQueryRequest} from '@rocicorp/zero/server';
import postgres from 'postgres';
import {z} from 'zod';
import {stopChildren} from '../src/processes.ts';

const runs = table('runs').from('run_list_rows').columns({jobId: string().from('job_id'), submittedAt: number().from('submitted_at')}).primaryKey('jobId');
const keys = table('keys').from('run_list_keys').columns({jobId: string().from('job_id'), key: string()}).primaryKey('jobId', 'key');
const viewers = table('viewers').from('viewer_keys').columns({viewer: string(), key: string()}).primaryKey('viewer', 'key');
const runRelations = relationships(runs, /** A run's keys. */ ({many}) => ({
  keys: many({sourceField: ['jobId'], destField: ['jobId'], destSchema: keys}),
}));
const keyRelations = relationships(keys, /** The accounts holding a key. */ ({many}) => ({
  viewers: many({sourceField: ['key'], destField: ['key'], destSchema: viewers}),
}));
const schema = createSchema({enableLegacyQueries: false, enableLegacyMutators: false, tables: [runs, keys, viewers], relationships: [runRelations, keyRelations]});
const zql = createBuilder(schema);
type Ctx = {userId: string};
const defineQuery = defineQueryWithType<typeof schema, Ctx>();
const queries = defineQueriesWithType<typeof schema>()({runs: {list: defineQuery(z.object({}), /** The 51 newest runs a key of the reader opens. */ ({ctx}) =>
  zql.runs.whereExists('keys', key => key.whereExists('viewers', viewer => viewer.where('viewer', ctx.userId))).orderBy('submittedAt', 'desc').orderBy('jobId', 'desc').limit(51))}});

process.on('unhandledRejection', /** Print a rejection's fields; the case deadline then fails and cleanup runs. */ reason => {
  console.error('unhandled rejection', JSON.stringify(reason), reason);
});
const RUNS = 14_800, USERS = 1_000, BENCHMARKS = 200, REPS = Number(process.env.GE_EQ15_REPS ?? 10);
// Off the worktree band (4848 + PORT − 3000), where another worktree's Zero may listen.
const DB = 'ge_test_eq_15_zero', PORT = Number(process.env.GE_EQ15_ZERO_PORT ?? 4991);
type View = {rows: {jobId: string}[]; at: number};
const signals = new Set<() => void>();
/** A monotonic clock in milliseconds. */
const now = (): number => performance.now();

/** Resolve at the client event that satisfies *done*, failing at a 30 s deadline. */
function until(done: () => boolean, message: string): Promise<number> {
  return new Promise(/** Register the listener and its one deadline. */ (resolve, reject) => {
    const timer = setTimeout(/** Fail at the deadline. */ () => {signals.delete(check); reject(new Error(message));}, 30_000);
    /** Check on each client event. */
    function check(): void {
      if (!done()) return;
      signals.delete(check);
      clearTimeout(timer);
      resolve(now());
    }
    signals.add(check);
    check();
  });
}

/** Seed production-sized rows, start zero-cache, and time each revoke case. */
async function main(): Promise<void> {
  // Homebrew's socket: 127.0.0.1:5432 here can be a forwarded container Postgres, and postgres.js cannot parse `[::1]`.
  Object.assign(process.env, {PGHOST: process.env.GE_EQ15_PGHOST ?? '/tmp', PGUSER: 'ge', PGPASSWORD: 'ge'});
  const admin = postgres('postgresql:///postgres', {onnotice: /** Quiet. */ () => {}});
  await dropDatabase(admin);
  await admin.unsafe(`CREATE DATABASE ${DB}`);
  const url = `postgresql:///${DB}`;
  const sql = postgres(url, {onnotice: /** Quiet. */ () => {}});
  const [{wal_level: wal}] = await sql`SHOW wal_level`;
  assert.equal(wal, 'logical');
  const seeded = now();
  await seed(sql);
  const sizes = await sql`SELECT (SELECT count(*) FROM run_list_rows)::int AS runs, (SELECT count(*) FROM run_list_keys)::int AS keys, (SELECT count(*) FROM viewer_keys)::int AS viewer_keys`;
  console.log(JSON.stringify({seeded: sizes[0], seedMs: Math.round(now() - seeded)}));
  const calls: {at: number; user: string; queries: number}[] = [];
  const server = createServer(async (request, response) => {
    const chunks: Buffer[] = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = JSON.parse(Buffer.concat(chunks).toString());
    const user = (request.headers.authorization ?? '').replace('Bearer ', '');
    calls.push({at: now(), user, queries: body[1]?.length ?? 0});
    const result = await handleQueryRequest({schema, userID: user, body, query: new URL(request.url!, 'http://localhost').searchParams,
      handler: /** Run the named query for the token's account. */ (name, args) => mustGetQuery(queries, name).fn({args, ctx: {userId: user}})});
    response.writeHead(200, {'content-type': 'application/json'}).end(JSON.stringify(result));
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const address = server.address();
  assert.ok(address && typeof address !== 'string');
  const replica = join(homedir(), '.cache/eq-15/zero-replica');
  await rm(replica, {recursive: true, force: true});
  await mkdir(replica, {recursive: true});
  const log = await open(join(homedir(), '.cache/eq-15/zero-cache.log'), 'w');
  const children = [spawn(process.execPath, [join(import.meta.dirname, '../node_modules/@rocicorp/zero/out/zero/src/cli.js')], {env: {...process.env,
    ZERO_APP_ID: 'ge_eq15', ZERO_APP_PUBLICATIONS: 'ge_eq15', ZERO_UPSTREAM_DB: url, ZERO_CVR_DB: url, ZERO_CHANGE_DB: url,
    ZERO_REPLICA_FILE: join(replica, 'replica.db'), ZERO_STORAGE_DB_TMP_DIR: replica, SQLITE_TMPDIR: replica, TMPDIR: replica,
    ZERO_PORT: String(PORT), ZERO_CHANGE_STREAMER_PORT: String(PORT + 1), ZERO_NUM_SYNC_WORKERS: '1', ZERO_ENABLE_TELEMETRY: 'false',
    ZERO_ENABLE_CRUD_MUTATIONS: 'false',
    // polling-allowed: security ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS M4 revoke
    ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '3600',
    // polling-allowed: security ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS M4 revoke
    ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '3600',
    ZERO_QUERY_URL: `http://127.0.0.1:${address.port}/query`, ZERO_MUTATE_URL: `http://127.0.0.1:${address.port}/disabled`,
    ZERO_ADMIN_PASSWORD: 'eq15-proof-only', ZERO_LOG_LEVEL: 'error'}, stdio: ['ignore', log.fd, log.fd]})];
  const clients: Zero<typeof schema, undefined, Ctx>[] = [];
  try {
    const started = now();
    const reader = await attach('u7', clients);
    const operator = await attach('u3', clients);
    console.log(JSON.stringify({firstLoadMs: Math.round(reader.at - started), operatorLoadMs: Math.round(operator.at - started), callsAtLoad: calls.length}));
    const quiet = calls.length;
    const results: Record<string, number[]> = {};
    /** Record one case's milliseconds. */
    const add = (name: string, ms: number): void => {(results[name] ??= []).push(Math.round(ms));};
    for (let rep = 0; rep < REPS; rep++) {
      // A run opened only through the reader's share of b7, then the share revoked.
      const shared = await fresh(sql, ['bench:b7', 'audience:evidence']);
      add('insert to tab', await until(() => has(reader, shared.id), 'shared run never arrived') - shared.at);
      let t = now();
      await sql`DELETE FROM viewer_keys WHERE viewer = 'u7' AND key = 'bench:b7'`;
      add('benchmark unshare', await until(() => !has(reader, shared.id), 'unshare never removed the run') - t);
      await sql`INSERT INTO viewer_keys VALUES ('u7', 'bench:b7')`;
      await until(() => has(reader, shared.id), 'reshare never returned the run');
      // A run every signed-in reader opens, held as a narrowing commit holds it.
      const open = await fresh(sql, ['audience:signed_in']);
      await until(() => has(reader, open.id), 'open run never arrived');
      t = now();
      await sql.begin(async tx => {
        await tx`INSERT INTO run_list_holds (job_id) VALUES (${open.id})`;
        await tx`DELETE FROM run_list_keys WHERE job_id = ${open.id}`;
      });
      add('hold (task private, trial owner-only)', await until(() => !has(reader, open.id), 'hold never removed the run') - t);
      // The pass: the hold goes in the commit that rewrites the keys without the reader's.
      await sql.begin(async tx => {
        await tx`DELETE FROM run_list_keys WHERE job_id = ${open.id}`;
        await tx`INSERT INTO run_list_keys VALUES (${open.id}, 'audience:evidence')`;
        await tx`DELETE FROM run_list_holds WHERE job_id = ${open.id}`;
      });
      await until(() => has(operator, open.id), 'operator never saw the rewritten run');
      assert.ok(!has(reader, open.id), 'the reader saw the run after the pass narrowed it');
      // A run the operator reads only through its role, then the role removed.
      t = now();
      await sql`DELETE FROM viewer_keys WHERE viewer = 'u3' AND key = 'audience:evidence'`;
      add('operator role removed', await until(() => !has(operator, open.id), 'role removal never removed the run') - t);
      await sql`INSERT INTO viewer_keys VALUES ('u3', 'audience:evidence')`;
      await until(() => has(operator, open.id), 'role return never returned the run');
      // A purge deletes the stored row, and its keys with it.
      t = now();
      await sql`DELETE FROM run_list_rows WHERE job_id = ${open.id}`;
      add('run purged', await until(() => !has(operator, open.id), 'purge never removed the run') - t);
      // A disabled account loses every key at once.
      const mine = await sql`SELECT key FROM viewer_keys WHERE viewer = 'u7'`;
      t = now();
      await sql`DELETE FROM viewer_keys WHERE viewer = 'u7'`;
      add('user disabled', await until(() => reader.rows.length === 0, 'disable never emptied the view') - t);
      t = now();
      await sql`INSERT INTO viewer_keys ${sql(mine.map(row => ({viewer: 'u7', key: row.key})))}`;
      add('re-enabled, 51 rows back', await until(() => reader.rows.length === 51, 'view never refilled') - t);
    }
    const summary = Object.fromEntries(Object.entries(results).map(([name, ms]) => {
      const sorted = [...ms].sort((a, b) => a - b);
      return [name, {n: ms.length, medianMs: sorted[Math.floor(sorted.length / 2)], maxMs: sorted.at(-1)}];
    }));
    console.log(JSON.stringify({cases: summary, queryCallsAfterLoad: calls.length - quiet, calls: calls.slice(quiet).map(c => ({user: c.user, queries: c.queries}))}, null, 1));
  } finally {
    await Promise.all(clients.map(client => client.close()));
    await stopChildren(children, 10_000);
    server.close();
    await sql.end();
    await dropDatabase(admin);
    await admin.end();
    await log.close();
  }
}

type Reader = View & {user: string};
/** Whether the reader's view holds *id*. */
function has(reader: Reader, id: string): boolean {
  return reader.rows.some(row => row.jobId === id);
}

/** Open one client for *user* and wait for its first 51 rows. */
async function attach(user: string, clients: Zero<typeof schema, undefined, Ctx>[]): Promise<Reader> {
  const client = new Zero<typeof schema, undefined, Ctx>({schema, userID: user, auth: user, cacheURL: `http://127.0.0.1:${PORT}`,
    kvStore: 'mem', storageKey: `eq15-${user}-${Date.now()}`, context: {userId: user}});
  clients.push(client);
  const reader: Reader = {user, rows: [], at: 0};
  client.materialize(queries.runs.list({})).addListener(/** Keep the latest rows and wake waiters. */ found => {
    reader.rows = JSON.parse(JSON.stringify(found));
    for (const signal of signals) signal();
  });
  reader.at = await until(() => reader.rows.length === 51, `client ${user} never loaded 51 rows`);
  return reader;
}

/** Commit one new newest run with *keys*, row and keys together as the pass writes them. */
async function fresh(sql: postgres.Sql, held: string[]): Promise<{id: string; at: number}> {
  const id = crypto.randomUUID();
  const at = now();
  await sql.begin(async tx => {
    await tx`INSERT INTO run_list_rows VALUES (${id}, now() + interval '1 day')`;
    await tx`INSERT INTO run_list_keys ${tx(held.map(key => ({job_id: id, key})))}`;
  });
  return {id, at};
}

/** Create the four tables at production size and publish them. */
async function seed(sql: postgres.Sql): Promise<void> {
  await sql.unsafe(`
    CREATE TABLE run_list_rows (job_id uuid PRIMARY KEY, submitted_at timestamptz NOT NULL);
    CREATE INDEX ix_runs_submitted ON run_list_rows (submitted_at DESC, job_id DESC);
    CREATE TABLE run_list_keys (job_id uuid REFERENCES run_list_rows ON DELETE CASCADE, key text, PRIMARY KEY (job_id, key));
    CREATE INDEX ix_run_list_keys_key ON run_list_keys (key);
    CREATE TABLE viewer_keys (viewer text, key text, PRIMARY KEY (viewer, key));
    CREATE INDEX ix_viewer_keys_key ON viewer_keys (key);
    CREATE TABLE run_list_holds (hold_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, job_id uuid NOT NULL);
    CREATE INDEX ix_holds_job ON run_list_holds (job_id);
    INSERT INTO run_list_rows SELECT md5(i::text)::uuid, now() - i * interval '1 minute' FROM generate_series(1, ${RUNS}) i;
    INSERT INTO run_list_keys SELECT md5(i::text)::uuid, k FROM generate_series(1, ${RUNS}) i CROSS JOIN LATERAL (VALUES
      (CASE WHEN i % 50 <> 0 THEN 'audience:evidence' END), (CASE WHEN i % 3 = 0 THEN 'audience:signed_in' END),
      ('user:u' || i % ${USERS}), (CASE WHEN i % 2 = 0 THEN 'bench:b' || i % ${BENCHMARKS} END),
      ('dataset:d' || i % 30), ('family:f' || i % 100)) AS v(k) WHERE k IS NOT NULL;
    INSERT INTO viewer_keys SELECT 'u' || u, k FROM generate_series(0, ${USERS - 1}) u CROSS JOIN LATERAL (VALUES
      ('audience:public'), ('audience:signed_in'), ('user:u' || u), (CASE WHEN u % 100 = 3 THEN 'audience:evidence' END),
      (CASE WHEN u < ${BENCHMARKS} THEN 'bench:b' || u END), (CASE WHEN u < ${BENCHMARKS} THEN 'bench_owner:b' || u END),
      ('bench:b' || (u * 7 + 1) % ${BENCHMARKS}), ('bench:b' || (u * 13 + 5) % ${BENCHMARKS})) AS v(k) WHERE k IS NOT NULL
      ON CONFLICT DO NOTHING;
    DELETE FROM viewer_keys WHERE viewer = 'u7' AND key LIKE 'bench%';
    INSERT INTO viewer_keys VALUES ('u7', 'bench:b7');
    CREATE PUBLICATION ge_eq15 FOR TABLE run_list_rows, run_list_keys, viewer_keys;`);
}

/** Drop the proof database and any replication slot zero-cache left on it. */
async function dropDatabase(admin: postgres.Sql): Promise<void> {
  await admin`SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots WHERE database = ${DB} AND NOT active`;
  await admin.unsafe(`DROP DATABASE IF EXISTS ${DB} WITH (FORCE)`);
}

await main();
