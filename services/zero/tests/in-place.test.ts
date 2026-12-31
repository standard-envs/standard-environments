import assert from 'node:assert/strict';
import test from 'node:test';
import type postgres from 'postgres';
// @ts-expect-error Zero ships no types for this module; a bump that moves it fails the last test here.
import {ensureShardSchema} from '../node_modules/@rocicorp/zero/out/zero-cache/src/services/change-source/pg/schema/init.js';
import {SHARD_SCHEMA_VERSION, openShard} from '../src/in-place.ts';

const MIGRATOR = 'ge-dev-migrator@general-envs-poc-20260824.iam';

/** A published list as Zero stores it: each table's columns, with facts openShard must not compare. */
const list = (tables: Record<string, string[]>, typeOID = 25) => ({indexes: [{name: `i${typeOID}`}], tables: Object.entries(tables)
  .map(([name, columns]) => ({schema: 'public', name, columns: Object.fromEntries(columns.map(column => [column, {typeOID}]))}))});
const NOW = {runs: ['run_id', 'score'], tasks: ['task_id']};
const OLD = {runs: ['run_id'], tasks: ['task_id']};

/** What lets converge see which tables Zero is still copying, and nothing else in that schema. */
const PENDING_GRANTS = [
  `GRANT USAGE ON SCHEMA "ge_display_0/cdc" TO "${MIGRATOR}"`,
  `GRANT SELECT ON "ge_display_0/cdc"."backfilling" TO "${MIGRATOR}"`,
];

/** Run openShard against a shard at one version (undefined: no shard yet), detection on or not, and return the statements that changed something. */
async function opened(version: number | undefined, told = list(NOW), copied: ReturnType<typeof list>[] = [], on = true, pending = true): Promise<string[]> {
  const changes: string[] = [];
  const answers = {
    /** Answer the catalog reads and record every change. */
    async unsafe(text: string) {
      if (text.includes('"backfilling"') && text.startsWith('SELECT')) return [{pending}];
      if (text.includes('to_regclass')) return [{exists: version !== undefined}];
      if (text.includes('"dataVersion"')) return [{version}];
      if (text.startsWith('SELECT "ddlDetection"')) return [{on}];
      if (text.includes('pg_get_userbyid')) return [{owner: MIGRATOR}];
      if (text.startsWith('SELECT')) return [{now: list(NOW), told, copied}];
      changes.push(text);
      return [];
    },
  };
  const sql = {
    /** Run the whole change as one transaction. */
    async begin(work: (tx: unknown) => Promise<unknown>) {return work(answers);},
  } as unknown as postgres.Sql;
  await openShard(sql);
  return changes;
}

test('a shard at the pinned version turns detection on and lets the migrator announce a change', async () => {
  const changes = await opened(SHARD_SCHEMA_VERSION);
  assert.deepEqual(changes, [
    'UPDATE "ge_display_0"."shardConfig" SET "ddlDetection" = true',
    'UPDATE "ge_display_0"."publishedSchema" SET current = "ge_display_0".schema_specs()',
    `GRANT USAGE ON SCHEMA "ge_display_0" TO "${MIGRATOR}"`,
    `GRANT SELECT, UPDATE ON "ge_display_0"."publishedSchema" TO "${MIGRATOR}"`,
    `GRANT SELECT ON "ge_display_0"."shardConfig" TO "${MIGRATOR}"`,
    ...PENDING_GRANTS,
  ]);
});

test('a shard whose first copy never finished still opens, without the list of pending copies', async () => {
  // Zero creates that table only after its first copy; granting on it would undo everything else.
  const changes = await opened(SHARD_SCHEMA_VERSION, list(NOW), [], true, false);
  assert.ok(changes.includes('UPDATE "ge_display_0"."shardConfig" SET "ddlDetection" = true'));
  assert.ok(changes.includes(`GRANT USAGE ON SCHEMA "ge_display_0" TO "${MIGRATOR}"`));
  assert.deepEqual(changes.filter(change => change.includes('/cdc')), []);
});

const RESET = 'UPDATE "ge_display_0/cdc"."replicationConfig" SET "resetRequired" = true';

test('a publication changed with no word to Zero makes Zero copy afresh once', async () => {
  const changes = await opened(SHARD_SCHEMA_VERSION, list(OLD), [list(OLD)]);
  assert.equal(changes[0], 'UPDATE "ge_display_0"."shardConfig" SET "ddlDetection" = true');
  assert.equal(changes[1], RESET);
  assert.equal(changes[2], 'UPDATE "ge_display_0"."publishedSchema" SET current = "ge_display_0".schema_specs()');
});

for (const [name, kept, on, told, copied] of [
  ['detection was on and Zero was told of the list', true, true, list(NOW), [list(OLD)]],
  // An addition in place, then a change back by hand: the replica holds more than it was first copied with.
  ['detection was on and only its first copy had the list', false, true, list(OLD), [list(NOW)]],
  ['detection was off and it was copied with the list', true, false, list(OLD), [list(NOW)]],
  ['detection was off and one replica was copied with another list', false, false, list(NOW), [list(NOW), list(OLD)]],
  ['detection was off and there is none', true, false, list(OLD), []],
  ['only an index, a type or the order differs', true, true, list({tasks: ['task_id'], runs: ['score', 'run_id']}, 20), []],
] as const) {
  test(`the replica is ${kept ? 'kept' : 'copied afresh'} when ${name}`, async () => {
    const changes = await opened(SHARD_SCHEMA_VERSION, told, [...copied], on);
    assert.ok(changes.length > 1);
    assert.equal(changes.includes(RESET), !kept);
  });
}

test('a shard this Zero will upgrade starts with detection off', async () => {
  assert.deepEqual(await opened(SHARD_SCHEMA_VERSION - 1), ['UPDATE "ge_display_0"."shardConfig" SET "ddlDetection" = false']);
});

test('a database Zero never started on is left alone', async () => {
  assert.deepEqual(await opened(undefined), []);
});

test('a shard that cannot be opened leaves Zero to start', async t => {
  const logged = t.mock.method(console, 'error', () => {});
  const refused = new Error('permission denied for table shardConfig');
  const sql = {/** Refuse the whole transaction. */ async begin() {throw refused;}} as unknown as postgres.Sql;
  await openShard(sql);
  assert.deepEqual(logged.mock.calls.map(call => call.arguments.at(-1)), [refused]);
});

test('the pinned shard version is the one the installed Zero migrates to', async () => {
  const lines: string[] = [];
  const log = {
    withContext: () => log, info: (line: string) => {lines.push(line);}, error() {}, warn() {}, async flush() {},
  };
  const stop = new Error('no database');
  const db = {/** Stop before the first statement, once Zero has named its version. */ async begin() {throw stop;}};
  await assert.rejects(ensureShardSchema(log as never, db as never, {appID: 'ge_display', shardNum: 0, publications: ['p']}, false));
  assert.match(lines[0], new RegExp(`at schema v${SHARD_SCHEMA_VERSION}$`));
});
