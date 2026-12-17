import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries, RUN_WINDOW, runDrivers, type RunCountReader} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops every call, so the SQLite source runs without a logger. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const ctx = {userId: 'u', keys: ['audience:public']};
/** Runs by number: 1 and 4 and 2 hold a reward, 3 and 5 hold none, and 4 and 2 tie on it. */
const RUNS: [number, number | null][] = [[1, 0.9], [2, 0.5], [3, null], [4, 0.5], [5, null]];

/** The run's id from its number, a lower-case UUID with hex letters so its upper-case form differs. */
const job = (n: number) => `abcdef00-0000-4000-8000-${String(n).padStart(12, '0')}`;
/** The task runs 1 and 2 belong to, the dataset run 3 is keyed to and the custom benchmark run 4 is keyed to, each as stored (lower case). */
const TASK = 'fedcba00-0000-4000-8000-000000000001', DATASET = 'fedcba00-0000-4000-8000-000000000002', BENCHMARK = 'fedcba00-0000-4000-8000-000000000003';

/** The Postgres `run_status` enum's labels in order; a stored run's `statusRank` is its status's place here, counted from 1. */
const RUN_STATUSES = ['pending', 'running', 'succeeded', 'failed', 'cancelled'];

/** An in-memory replica of the run tables and their jobs under the schema's own names, holding RUNS and their keys, the *running* ones
 *  in flight; a *hidden* run lacks the public key, and *held* names the keys a run holds beside it. Job 6 has no run row and no key. */
function replica(running: number[] = [], hidden: number[] = [], held: Record<number, string[]> = {}): QueryDelegate {
  return new QueryDelegate(silent, replicaDatabase(running, hidden, held), schema);
}

/** `replica`'s SQLite database, with the indexes Zero copies from Postgres; *statuses* sets a run's status, and its rank with it. */
function replicaDatabase(running: number[] = [], hidden: number[] = [], held: Record<number, string[]> = {}, statuses: Record<number, string> = {}) {
  const db = new Database(silent, ':memory:');
  db.exec(`CREATE TABLE "runList" ("jobId" TEXT PRIMARY KEY, "row" TEXT, "submittedBy" TEXT, "submittedAt" REAL, "status" TEXT, "statusRank" REAL,
    "hasReward" INTEGER, "bestReward" REAL, "taskId" TEXT, "grouped" INTEGER, "graded" INTEGER, "purged" INTEGER, "computedAt" REAL)`);
  db.exec('CREATE INDEX "ix_run_list_rows_submitted" ON "runList" ("submittedAt" DESC, "jobId" DESC)');
  db.exec('CREATE INDEX "ix_run_list_rows_status_rank" ON "runList" ("statusRank", "jobId")');
  db.exec('CREATE TABLE "runListKeys" ("jobId" TEXT, "key" TEXT, PRIMARY KEY ("jobId", "key"))');
  db.exec('CREATE INDEX "ix_run_list_keys_key" ON "runListKeys" ("key", "jobId")');
  db.exec('CREATE TABLE "runListParts" ("jobId" TEXT, "part" TEXT, "key" TEXT, "hasPreference" INTEGER, "preference" TEXT, "hasOutcomes" INTEGER, "outcomes" TEXT, PRIMARY KEY ("jobId", "part", "key"))');
  db.exec('CREATE TABLE "jobs" ("jobId" TEXT PRIMARY KEY, "taskId" TEXT, "kind" TEXT, "status" TEXT, "submittedAt" REAL, "startedAt" REAL, "finishedAt" REAL)');
  for (const [n, reward] of RUNS) {
    const status = statuses[n] ?? (running.includes(n) ? 'running' : 'succeeded');
    db.prepare(`INSERT INTO "runList" VALUES (?, '{}', NULL, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0)`)
      .run(job(n), 1000 + n, status, RUN_STATUSES.indexOf(status) + 1, reward === null ? 0 : 1, reward, n <= 2 ? TASK : null);
    db.prepare(`INSERT INTO "jobs" VALUES (?, NULL, 'harbor_run', ?, ?, NULL, NULL)`).run(job(n), status, 1000 + n);
    for (const key of [...(hidden.includes(n) ? [] : ['audience:public']), ...(n === 3 ? [`dataset:${DATASET}`] : []), ...(n === 4 ? [`cb:${BENCHMARK}`] : []), ...(held[n] ?? [])]) {
      db.prepare('INSERT INTO "runListKeys" VALUES (?, ?)').run(job(n), key);
    }
  }
  db.prepare(`INSERT INTO "jobs" VALUES (?, NULL, 'harbor_run', 'running', 1006, NULL, NULL)`).run(job(6));
  db.prepare('INSERT INTO "runListParts" ("jobId", "part", "key", "hasPreference", "preference", "hasOutcomes") VALUES (?, ?, ?, ?, ?, 0)').run(job(1), 'submitter_part', 'user:alice', 1, JSON.stringify({human_preference: {preferred_count: 2}}));
  db.prepare('INSERT INTO "runListParts" ("jobId", "part", "key", "hasPreference", "preference", "hasOutcomes") VALUES (?, ?, ?, ?, ?, 0)').run(job(1), 'submitter_part', 'user:bob', 1, JSON.stringify({human_preference: null}));
  db.prepare('INSERT INTO "runListParts" ("jobId", "part", "key", "hasPreference", "preference", "hasOutcomes") VALUES (?, ?, ?, ?, ?, 0)').run(job(1), 'share_part', `live:${job(4)}`, 1, JSON.stringify({human_preference: {preferred_count: 7}}));
  db.prepare('INSERT INTO "runListParts" ("jobId", "part", "key", "hasPreference", "preference", "hasOutcomes") VALUES (?, ?, ?, ?, ?, 0)').run(job(1), 'evidence_part', 'audience:evidence', 0, null);
  return db;
}

/** Each run query returns only the viewer's preference, including explicit nulls. */
test('runs queries return only the viewer\'s preference parts, including an explicit null', async () => {
  const delegate = replica([1]);
  for (const [name, args] of [['runs.list', {}], ['runs.active', {}], ['runs.byIds', {jobIds: [job(1)]}]] as const) {
    for (const [user, expected] of [['alice', {preferred_count: 2}], ['bob', null]] as const) {
      const context = {userId: user, keys: ['audience:public', `user:${user}`]};
      const rows = await delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: context as any}) as any) as any[];
      const row = rows.find(item => item.jobId === job(1));
      assert.deepEqual(row.preferenceParts?.map((part: any) => part.preference), [{human_preference: expected}], `${name} for ${user}`);
    }
  }
});

/** A part is delivered by its key alone, so a reader holding none of a run's part keys sees the run with no preference. */
test('a viewer holding none of a run\'s part keys reads the run with no preference part', async () => {
  const delegate = replica();
  for (const keys of [['audience:public'], ['audience:public', 'audience:evidence'], ['audience:public', 'user:carol']]) {
    const rows = await delegate.run(mustGetQuery(queries, 'runs.byIds').fn({args: {jobIds: [job(1)]}, ctx: {userId: 'u', keys}}) as any) as any[];
    assert.deepEqual(rows.map(row => row.jobId), [job(1)]);
    assert.deepEqual(rows[0].preferenceParts, [], keys.join(' '));
  }
});

/** The listed runs a `runs.list` query returns on the replica, as {id, cursor} pairs in order. */
async function listed(delegate: QueryDelegate, args: unknown, context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.list').fn({args: args as any, ctx: context as any}) as any) as any[];
  return rows.map(row => ({id: row.jobId as string, cursor: {jobId: row.jobId, submittedAt: row.submittedAt, statusRank: row.statusRank,
    hasReward: row.hasReward, bestReward: row.bestReward}}));
}

/** The runs `runs.byIds` returns on the replica for the ids asked, sorted so the order asserts nothing. */
async function byIds(delegate: QueryDelegate, jobIds: string[], context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.byIds').fn({args: {jobIds} as any, ctx: context as any}) as any) as any[];
  return rows.map(row => row.jobId as string).sort();
}

/** The runs `runs.active` returns on the replica for *args*, in its order. */
async function active(delegate: QueryDelegate, context: object = ctx, args: object = {}) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.active').fn({args: args as any, ctx: context as any}) as any) as any[];
  return rows.map(row => row.jobId as string);
}

/** The jobs `jobs.viewport` returns on the replica for the ids asked, sorted so the order asserts nothing. */
async function viewport(delegate: QueryDelegate, jobIds: string[], context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'jobs.viewport').fn({args: {jobIds} as any, ctx: context as any}) as any) as any[];
  return rows.map(row => row.jobId as string).sort();
}

const SHARED = 'bench:fedcba00-0000-4000-8000-000000000009';
const EVERY = [1, 2, 3, 4, 5, 6].map(job);

/** Runs 1, 3 and 4 are public, run 2 is open by a shared benchmark and run 5 by its submitter; each viewer's list opens only its own. */
test('a viewer\'s keys open exactly the runs and jobs whose stored keys they match, on every query', async () => {
  const delegate = replica([1, 2, 3, 4, 5], [2, 5], {2: [SHARED], 5: ['user:alice']});
  for (const [keys, shown] of [[['audience:public'], [4, 3, 1]], [['audience:public', 'user:alice'], [5, 4, 3, 1]],
    [['audience:public', 'user:bob', SHARED], [4, 3, 2, 1]], [['user:bob'], []], [[SHARED, 'user:alice'], [5, 2]]] as const) {
    const context = {userId: 'u', keys};
    const sorted = shown.map(job).sort();
    assert.deepEqual((await listed(delegate, {}, context)).map(r => r.id), shown.map(job), `list for ${keys.join(' ')}`);
    assert.deepEqual(await active(delegate, context), shown.map(job), `active for ${keys.join(' ')}`);
    assert.deepEqual(await byIds(delegate, EVERY, context), sorted, `byIds for ${keys.join(' ')}`);
    assert.deepEqual(await viewport(delegate, EVERY, context), sorted, `jobs for ${keys.join(' ')}`);
  }
});

/** The handler refuses an empty list, and the queries hold the same line against real rows. */
test('an empty key list returns no run and no job from any query', async () => {
  const delegate = replica([1, 2, 3, 4, 5]);
  const none = {userId: 'u', keys: []};
  assert.deepEqual(await listed(delegate, {}, none), []);
  assert.deepEqual(await active(delegate, none), []);
  assert.deepEqual(await byIds(delegate, EVERY, none), []);
  assert.deepEqual(await viewport(delegate, EVERY, none), []);
});

/** A scope must not tell a viewer which runs a benchmark's tasks have unless the benchmark is theirs to read or is published. */
test('a custom benchmark scope lists its runs only to a reader of the benchmark, or to anyone once it is published', async () => {
  const scope = {customBenchmarkId: BENCHMARK};
  const reader = /** A viewer whose stored list holds `audience:public` and *keys*. */ (...keys: string[]) => ({userId: 'u', keys: ['audience:public', ...keys]});
  // Run 4 is a public run of a member task: everyone reads it, and only a reader of the benchmark finds it under the scope.
  const unpublished = replica();
  assert.deepEqual((await listed(unpublished, {scope})).map(r => r.id), []);
  assert.deepEqual((await listed(unpublished, {scope}, reader(SHARED))).map(r => r.id), [], 'a reader of another benchmark');
  for (const key of [`bench:${BENCHMARK}`, `bench_owner:${BENCHMARK}`, 'audience:evidence']) {
    assert.deepEqual((await listed(unpublished, {scope}, reader(key))).map(r => r.id), [job(4)], key);
  }
  assert.deepEqual((await listed(replica([], [], {4: [`cb:open:${BENCHMARK}`]}), {scope})).map(r => r.id), [job(4)]);
  const organization = replica([], [], {4: [`cb:org_member:acme:${BENCHMARK}`]});
  assert.deepEqual((await listed(organization, {scope}, reader('org_member:acme'))).map(r => r.id), [job(4)], 'a member of its organization');
  assert.deepEqual((await listed(organization, {scope}, reader('org_member:other'))).map(r => r.id), [], 'a member of another');
  // The browser holds no keys and must keep the row under the one scope key the server sent it.
  const synced = replica([], [5], {5: [`cb:org_member:acme:${BENCHMARK}`]});
  assert.deepEqual((await listed(synced, {scope}, {userId: 'u'})).map(r => r.id), [job(5), job(4)]);
  const closed = replica([], [4], {4: [`cb:org_member:acme:${BENCHMARK}`]});
  assert.deepEqual((await listed(closed, {scope}, reader('org_member:acme'))).map(r => r.id), [], 'a teammate\'s run');
  // The scope opens nothing: a run no key of the viewer's opens stays out, published benchmark or not.
  const hidden = replica([], [4], {4: [`cb:open:${BENCHMARK}`]});
  assert.deepEqual((await listed(hidden, {scope})).map(r => r.id), []);
  assert.deepEqual((await listed(hidden, {scope}, reader(`bench:${BENCHMARK}`))).map(r => r.id), []);
});

/** A job the page names stays only while a key of its run matches; the ids narrow, they never open. */
test('jobs.viewport returns exactly the visible jobs it is asked for', async () => {
  const delegate = replica();
  assert.deepEqual(await viewport(delegate, [job(2), job(4)]), [job(2), job(4)]);
  assert.deepEqual(await viewport(delegate, [job(6)]), []);
});

/** The ids narrow the visible set, so a search page syncs only its own rows. */
test('runs.byIds returns exactly the visible runs it is asked for, not every visible run', async () => {
  const delegate = replica();
  assert.deepEqual(await byIds(delegate, [job(2), job(4)]), [job(2), job(4)]);
  assert.deepEqual(await byIds(delegate, [job(3)]), [job(3)]);
});

/** REST parses a UUID in any case, so an upper-case one must find the runs stored under its lower-case form. */
test('a task, dataset or custom benchmark written in upper case scopes the list as its lower-case form does', async () => {
  const delegate = replica([], [], {4: [`cb:open:${BENCHMARK}`]});
  for (const [scope, expected] of [[{taskId: TASK}, [2, 1]], [{datasetId: DATASET}, [3]], [{customBenchmarkId: BENCHMARK}, [4]]] as const) {
    const upper = Object.fromEntries(Object.entries(scope).map(([name, id]) => [name, id.toUpperCase()]));
    assert.deepEqual((await listed(delegate, {scope})).map(r => r.id), expected.map(job), `${JSON.stringify(scope)} as stored`);
    assert.deepEqual((await listed(delegate, {scope: upper})).map(r => r.id), expected.map(job), `${JSON.stringify(upper)} in upper case`);
  }
});

/** The same case rule for ids a caller names, as REST accepts them. */
test('run ids written in upper case are asked for by runs.byIds as their lower-case form', async () => {
  assert.deepEqual(await byIds(replica(), [job(2), job(4)].map(id => id.toUpperCase())), [job(2), job(4)]);
});

/** The same case rule for a cursor's job id, its final tiebreak. */
test('a cursor whose job id is in upper case pages the same rows as the lower-case one', async () => {
  const delegate = replica();
  for (const order of ['desc', 'asc'] as const) {
    for (const {cursor} of await listed(delegate, {sort: 'reward', order})) {
      const lower = await listed(delegate, {sort: 'reward', order, start: cursor});
      const upper = await listed(delegate, {sort: 'reward', order, start: {...cursor, jobId: cursor.jobId.toUpperCase()}});
      assert.deepEqual(upper.map(r => r.id), lower.map(r => r.id), `${order} after ${cursor.jobId.toUpperCase()}`);
    }
  }
});

/** Zero 1.11.5 reads a missing or null cursor field as null (`gatherStartConstraints`), so a no-reward cursor pages on. */
test('paging by reward from every row, including the last with a reward and the first without, returns exactly the rows after it', async () => {
  const delegate = replica();
  const expected = {desc: [1, 4, 2, 5, 3], asc: [4, 2, 1, 5, 3]};
  for (const order of ['desc', 'asc'] as const) {
    const all = await listed(delegate, {sort: 'reward', order});
    assert.deepEqual(all.map(r => r.id), expected[order].map(job));
    for (const [i, {cursor}] of all.entries()) {
      const next = await listed(delegate, {sort: 'reward', order, start: cursor});
      assert.deepEqual(next.map(r => r.id), all.slice(i + 1).map(r => r.id), `${order} after ${cursor.jobId} (hasReward ${cursor.hasReward}, bestReward ${cursor.bestReward})`);
    }
  }
});

/** The strip is every run in flight: no other status reaches it, however it is asked for. */
test('runs.active returns every pending or running run and no other, newest first, with or without a scope or a submitter', async () => {
  // Run 3 is pending and keyed to the dataset, run 4 running and keyed to the benchmark; the other three have finished.
  const db = replicaDatabase([], [], {}, {1: 'failed', 2: 'succeeded', 3: 'pending', 4: 'running', 5: 'cancelled'});
  db.prepare('UPDATE "runList" SET "submittedBy" = ? WHERE "jobId" IN (?, ?)').run('alice', job(1), job(3));
  const delegate = new QueryDelegate(silent, db, schema);
  const reader = {userId: 'u', keys: ['audience:public', `bench:${BENCHMARK}`]};
  for (const [args, shown] of [[{}, [4, 3]], [{submittedBy: 'alice'}, [3]], [{scope: {datasetId: DATASET}}, [3]],
    [{scope: {customBenchmarkId: BENCHMARK}}, [4]], [{scope: {customBenchmarkId: BENCHMARK}, submittedBy: 'alice'}, []]] as const) {
    assert.deepEqual(await active(delegate, reader, args), shown.map(job), JSON.stringify(args));
  }
});

/** SQLite's plan for each statement `runs.active` sends to the run table, on a replica planned as production's run table is. */
async function runTablePlans(args: object, context: object): Promise<string[]> {
  const db = replicaDatabase([3, 4]);
  // Production's row count (about 19,490 in Zero's log, 2026-12-09 UTC) over five ranks, and no stat4: Zero analyzes under a limit.
  db.exec('ANALYZE');
  db.exec(`DELETE FROM sqlite_stat1 WHERE tbl = 'runList'`);
  db.exec('DELETE FROM sqlite_stat4');
  for (const [index, stat] of [['ix_run_list_rows_submitted', '19490 1 1'], ['ix_run_list_rows_status_rank', '19490 3898 1'], ['sqlite_autoindex_runList_1', '19490 1']]) {
    db.prepare(`INSERT INTO sqlite_stat1 VALUES ('runList', ?, ?)`).run(index, stat);
  }
  db.exec('ANALYZE sqlite_schema');
  const sent: string[] = [], prepare = db.prepare.bind(db);
  db.prepare = (sql: string) => (/^SELECT [^]*? FROM "runList" /.test(sql) && sent.push(sql), prepare(sql));
  await new QueryDelegate(silent, db, schema).run(mustGetQuery(queries, 'runs.active').fn({args: args as any, ctx: context as any}) as any);
  return sent.map(sql => prepare(`EXPLAIN QUERY PLAN ${sql}`).all(...Array(sql.split('?').length - 1).fill(null)).map((step: any) => step.detail).join(' | '));
}

/** Production's run table on 2026-12-09 at a tenth of its size: half the runs in one benchmark, as RandomBench held 7,693 of 19,490, 497 older runs in
 *  a dataset, as Apex V1.1's are, 199 of the newest in another, a tenth grouped, five in a small one, five running; `u1` submits most, `u2` some and `u3` five. */
const PLANNED_RUNS = 2000, BIG = 'fedcba00-0000-4000-8000-000000000010', SMALL = 'fedcba00-0000-4000-8000-000000000011';
const OLD = 'fedcba00-0000-4000-8000-000000000012', RECENT = 'fedcba00-0000-4000-8000-000000000013';
// Review finding (an in-memory replica is a database Tests rule 5 bars) left as is: Zero's replica is in-process SQLite, which
// `replicaDatabase` above and 16 other Zero test files also build in memory; rule 5's STA-107 removed the `ge_test_*` Postgres fixtures, and rule 9 keeps
// real rows where no mock exercises the behavior: only SQLite's own planner shows which run rows a read visits.
/** The planned replica's database, its runs as stored (newest last) and each key's stored count, as the handler reads them. */
function plannedReplica() {
  const db = new Database(silent, ':memory:');
  db.exec(`CREATE TABLE "runList" ("jobId" TEXT PRIMARY KEY, "row" TEXT, "submittedBy" TEXT, "submittedAt" REAL, "status" TEXT, "statusRank" REAL,
    "hasReward" INTEGER, "bestReward" REAL, "taskId" TEXT, "grouped" INTEGER, "graded" INTEGER, "purged" INTEGER, "computedAt" REAL)`);
  db.exec('CREATE INDEX "ix_run_list_rows_submitted" ON "runList" ("submittedAt" DESC, "jobId" DESC)');
  db.exec('CREATE TABLE "runListKeys" ("jobId" TEXT, "key" TEXT, PRIMARY KEY ("jobId", "key"))');
  db.exec('CREATE INDEX "ix_run_list_keys_key" ON "runListKeys" ("key", "jobId")');
  db.exec('CREATE TABLE "runListParts" ("jobId" TEXT, "part" TEXT, "key" TEXT, "hasPreference" INTEGER, "preference" TEXT, "hasOutcomes" INTEGER, "outcomes" TEXT, PRIMARY KEY ("jobId", "part", "key"))');
  const runs: {id: string; submitter: string; keys: string[]; grouped: boolean}[] = [];
  for (let n = 1; n <= PLANNED_RUNS; n++) {
    const big = n % 2 === 0, small = !big && n % 400 === 1;
    let submitter = 'u1', dataset = `fedcba00-0000-4000-8000-0000000001${String(n % 60).padStart(2, '0')}`;
    if (big && n % 400 === 0) submitter = 'u3';
    else if (n % (big ? 50 : 5) === 0) submitter = 'u2';
    if (small) dataset = SMALL;
    else if (n < 1000) dataset = OLD;
    else if (n >= 1600) dataset = RECENT;
    const scope = big ? [`cb:${BIG}`] : [`dataset:${dataset}`];
    const keys = [...scope, `user:${submitter}`, `family:acme/task${n % 300}`, `agent:agent${n % 8}`, 'audience:public'];
    const running = n % 400 === 200, grouped = scope[0] === `dataset:${RECENT}` && n % 10 === 3;
    db.prepare(`INSERT INTO "runList" VALUES (?, '{}', ?, ?, ?, ?, 0, NULL, NULL, ?, 0, 0, 0)`).run(job(n), submitter, 1000 + n, running ? 'running' : 'succeeded', running ? 2 : 3,
      grouped ? 1 : 0);
    for (const key of keys) db.prepare('INSERT INTO "runListKeys" VALUES (?, ?)').run(job(n), key);
    runs.push({id: job(n), submitter, keys, grouped});
  }
  // zero-cache gathers statistics under an analysis limit, so its replica holds sqlite_stat1 and no stat4.
  db.exec('ANALYZE');
  db.exec('DELETE FROM sqlite_stat4');
  db.exec('ANALYZE sqlite_schema');
  const held = new Map<string, number>();
  for (const key of runs.flatMap(run => run.keys)) held.set(key, (held.get(key) ?? 0) + 1);
  return {db, runs, held: Object.fromEntries(held)};
}
const planned = plannedReplica();
/** The query server's two reads as Postgres answers them over these runs: the count of each key that has runs, and whether reading newest
 *  first keeps a whole window among the first *within* runs (every list read here is newest first, unbounded and holds no purged run). */
const plannedReader: RunCountReader = {
  keys: /** Each key's stored count, leaving out a key no run holds. */ async keys => Object.fromEntries(keys.flatMap(key => key in planned.held ? [[key, planned.held[key]]] : [])),
  fills: /** Whether the newest *within* runs hold a window that matches every set and *grouped*. */ async (walks, viewerKeys) =>
    walks.map(({walk: {sets, grouped}, within}) => [...planned.runs].reverse().slice(0, within)
      .filter(run => (grouped === undefined || run.grouped === grouped)
        && [...sets, viewerKeys].every(set => set.some(key => run.keys.includes(key)))).length >= RUN_WINDOW),
};

/** `runs.list` through Zero's own planner and cost model, as zero-cache runs it: the ids it returns in order, and the run rows SQLite visited. */
async function plannedList(args: object, context: object): Promise<{ids: string[]; visited: number}> {
  // The cost model and pipeline builder ship without type declarations, so they load by path.
  const zero = /** One of Zero's modules, by its path under `out/`. */ (path: string) => import(new URL(`../node_modules/@rocicorp/zero/out/${path}`, import.meta.url).href);
  const [{createSQLiteCostModel}, {buildPipeline}, {asQueryInternals}] = await Promise.all(
    ['zqlite/src/sqlite-cost-model.js', 'zql/src/builder/builder.js', 'zql/src/query/query-internals.js'].map(zero));
  const {db} = planned, prepare = db.prepare.bind(db);
  let visited = 0;
  db.prepare = /** Prepare as SQLite does, counting the run rows the statement's reads visit. */ (sql: string) => {
    const statement: any = prepare(sql), batches = statement.batches.bind(statement);
    statement.batches = /** Read as SQLite does, with the statement's scan counts started afresh. */ (params: unknown[]) => {
      statement.scanStatusReset();
      const cursor = batches(params);
      return {next: /** The next rows, as SQLite gives them. */ (capacity: number) => cursor.next(capacity),
        /** Add the run rows this read visited, then close it. */ close() {
        // Each loop's SQLITE_SCANSTAT_NVISIT (1) over the run table, named by its SQLITE_SCANSTAT_EXPLAIN (4); SELECTID (5) ends the loops.
        for (let loop = 0; statement.scanStatus(loop, 5, 1) !== undefined; loop++) {
          if (/^(SCAN|SEARCH) runList( |$)/.test(statement.scanStatus(loop, 4, 1) ?? '')) visited += Number(statement.scanStatus(loop, 1, 1) ?? 0);
        }
        cursor.close();
      }};
    };
    return statement;
  };
  try {
    const tables = new Map(Object.entries(schema.tables).map(([name, table]) => [name, {zqlSpec: table.columns}]));
    const ast = asQueryInternals(mustGetQuery(queries, 'runs.list').fn({args: args as any, ctx: context as any})).ast;
    const input = buildPipeline(ast, new QueryDelegate(silent, db, schema), 'planned', createSQLiteCostModel(db, tables));
    const ids: string[] = [];
    for (const node of input.fetch({})) {
      if (node === 'yield') continue;
      ids.push(node.row.jobId);
      for (const related of Object.values(node.relationships)) [...(related as () => Iterable<unknown>)()];
    }
    return {ids, visited};
  } finally {
    db.prepare = prepare;
  }
}

/** On 2026-12-09 Zero's planner read all 7,693 RandomBench runs in 256-id chunks for one 51-row window (7.8 s on a cold replica). */
test('runs.list visits run rows in proportion to its window, or to the fewest runs one of its keys holds', async () => {
  const scope = {customBenchmarkId: BIG};
  const reader = /** A viewer holding the public audience, *user*'s own key and the benchmark's grant. */ (user: string) =>
    ({userId: user, keys: ['audience:public', `user:${user}`, `bench:${BIG}`]});
  for (const [args, context, most] of [
    [{scope, submittedBy: 'u1'}, reader('u1'), 3 * 51],
    [{scope}, reader('u1'), 3 * 51],
    [{scope, submittedBy: 'u2'}, reader('u2'), planned.held['user:u2']],
    [{scope, submittedBy: 'u3'}, reader('u3'), planned.held['user:u3']],
    [{scope: {datasetId: SMALL}}, reader('u1'), planned.held[`dataset:${SMALL}`]],
    // Reading newest first would pass a thousand newer runs before the old dataset's first, so its key starts the read.
    [{scope: {datasetId: OLD}}, reader('u1'), planned.held[`dataset:${OLD}`]],
    // A dataset tab lists ungrouped runs, and the recent dataset's ungrouped runs fill a window long before its key's runs are all read.
    [{scope: {datasetId: RECENT, grouped: false}}, reader('u1'), 3 * 51],
    // No count or index sizes a status filter, so the planner chooses, since reading in window order could visit every run.
    [{scope, statuses: ['running']}, reader('u1'), planned.held[`cb:${BIG}`]],
  ] as const) {
    const {ids, visited} = await plannedList(args, {...context, runDrivers: await runDrivers(plannedReader, [args], context)});
    assert.ok(ids.length > 0 && visited > 0, `${JSON.stringify(args)} read no run`);
    assert.ok(visited <= most, `${JSON.stringify(args)} visited ${visited} run rows, more than ${most}`);
  }
});

/** The counts choose only what drives the read, so under any counts, true or not, the list returns the rows a plain filter of the stored runs gives. */
test('runs.list returns the same rows in the same order whichever key or the runs drive it', async () => {
  const scope = {customBenchmarkId: BIG}, keys = ['audience:public', 'user:u1', `bench:${BIG}`];
  const expected = planned.runs.filter(run => run.keys.includes(`cb:${BIG}`) && run.submitter === 'u1').map(run => run.id).reverse().slice(0, 51);
  for (const [driver, held] of [['scope', {[`cb:${BIG}`]: 1, 'user:u1': PLANNED_RUNS}], ['submitter', {[`cb:${BIG}`]: PLANNED_RUNS, 'user:u1': 1}],
    ['runs', {[`cb:${BIG}`]: PLANNED_RUNS, 'user:u1': PLANNED_RUNS}], ['planner', undefined]] as const) {
    const args = {scope, submittedBy: 'u1'}, context = {userId: 'u1', keys};
    const counts = held && {keys: /** The case's counts. */ async () => held, fills: /** Every walk fills a window. */ async () => [true]};
    const chosen = counts && await runDrivers(counts, [args], context);
    assert.equal(chosen && Object.values(chosen)[0], {scope: `cb:${BIG}`, submitter: 'user:u1', runs: null, planner: undefined}[driver]);
    assert.deepEqual((await plannedList(args, {...context, runDrivers: chosen})).ids, expected, `driven by the ${driver}`);
  }
});

/** On 2026-12-09 the strip held Zero's one sync worker for 10.7 s: SQLite cannot size Zero's status list, so it read every stored run. */
test('runs.active reads the run table only through its rank index, in every form it is asked in', async () => {
  const reader = {userId: 'u', keys: ['audience:public', `bench:${BENCHMARK}`]};
  for (const args of [{}, {submittedBy: 'alice'}, {scope: {customBenchmarkId: BENCHMARK}}, {scope: {datasetId: DATASET}}]) {
    const plans = await runTablePlans(args, reader);
    assert.ok(plans.length > 0, `${JSON.stringify(args)} sent no statement to the run table`);
    for (const plan of plans) assert.match(plan, /^SEARCH runList USING INDEX ix_run_list_rows_status_rank /, `${JSON.stringify(args)}: ${plan}`);
  }
});
