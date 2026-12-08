import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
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

/** An in-memory replica of the run tables and their jobs under the schema's own names, holding RUNS and their keys, the *running* ones
 *  in flight; a *hidden* run lacks the public key, and *held* names the keys a run holds beside it. Job 6 has no run row and no key. */
function replica(running: number[] = [], hidden: number[] = [], held: Record<number, string[]> = {}): QueryDelegate {
  const db = new Database(silent, ':memory:');
  db.exec(`CREATE TABLE "runList" ("jobId" TEXT PRIMARY KEY, "row" TEXT, "submittedBy" TEXT, "submittedAt" REAL, "status" TEXT, "statusRank" REAL,
    "hasReward" INTEGER, "bestReward" REAL, "taskId" TEXT, "grouped" INTEGER, "graded" INTEGER, "purged" INTEGER, "computedAt" REAL)`);
  db.exec('CREATE TABLE "runListKeys" ("jobId" TEXT, "key" TEXT, PRIMARY KEY ("jobId", "key"))');
  db.exec('CREATE TABLE "runListParts" ("jobId" TEXT, "part" TEXT, "key" TEXT, "hasPreference" INTEGER, "preference" TEXT, "hasOutcomes" INTEGER, "outcomes" TEXT, PRIMARY KEY ("jobId", "part", "key"))');
  db.exec('CREATE TABLE "jobs" ("jobId" TEXT PRIMARY KEY, "taskId" TEXT, "kind" TEXT, "status" TEXT, "submittedAt" REAL, "startedAt" REAL, "finishedAt" REAL)');
  for (const [n, reward] of RUNS) {
    const status = running.includes(n) ? 'running' : 'succeeded';
    db.prepare(`INSERT INTO "runList" VALUES (?, '{}', NULL, ?, ?, 2, ?, ?, ?, 0, 0, 0, 0)`)
      .run(job(n), 1000 + n, status, reward === null ? 0 : 1, reward, n <= 2 ? TASK : null);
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
  return new QueryDelegate(silent, db, schema);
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

/** The runs `runs.active` returns on the replica, in its order. */
async function active(delegate: QueryDelegate, context: object = ctx) {
  const rows = await delegate.run(mustGetQuery(queries, 'runs.active').fn({args: {} as any, ctx: context as any}) as any) as any[];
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
