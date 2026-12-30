import assert from 'node:assert/strict';
import test from 'node:test';
import type postgres from 'postgres';
// @ts-expect-error Zero ships no types for this module; a bump that moves it fails the last test here.
import {ensureShardSchema} from '../node_modules/@rocicorp/zero/out/zero-cache/src/services/change-source/pg/schema/init.js';
import {SHARD_SCHEMA_VERSION, openShard} from '../src/in-place.ts';

const MIGRATOR = 'ge-dev-migrator@general-envs-poc-20260824.iam';

/** Run openShard against a shard at one version (undefined: no shard yet) and return the statements that changed something. */
async function opened(version: number | undefined): Promise<string[]> {
  const changes: string[] = [];
  const answers = {
    /** Answer the two catalog reads and record every change. */
    async unsafe(text: string) {
      if (text.includes('to_regclass')) return [{exists: version !== undefined}];
      if (text.includes('"dataVersion"')) return [{version}];
      if (text.includes('pg_get_userbyid')) return [{owner: MIGRATOR}];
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
    `GRANT USAGE ON SCHEMA "ge_display_0" TO "${MIGRATOR}"`,
    `GRANT SELECT, UPDATE ON "ge_display_0"."publishedSchema" TO "${MIGRATOR}"`,
    `GRANT SELECT ON "ge_display_0"."shardConfig" TO "${MIGRATOR}"`,
  ]);
});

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
