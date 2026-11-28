import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {handleRequest} from '../src/handler.ts';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(function () {}, {get: (_target, name) => (name === 'withContext' ? () => silent : () => undefined), apply: () => undefined});
const DATASET = 'abcdef00-0000-4000-8000-000000000001';
const BENCHMARK = 'abcdef00-0000-4000-8000-000000000002';
const OTHER = 'abcdef00-0000-4000-8000-000000000003';
const SAFE = 'abcdef00-0000-4000-8000-000000000004';
const WITHHELD = 'abcdef00-0000-4000-8000-000000000005';
const UNRELATED = 'abcdef00-0000-4000-8000-000000000006';

test('the transform carries the withheld grant source into a full list peer check', async () => {
  const request = new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: 'Bearer scoped-token'},
    body: JSON.stringify(['transform', [{id: 'q1', name: 'runGroups.forSource', args: [{datasetId: DATASET}]}]])});
  const response = await handleRequest(request, 'https://api.example.test',
    /** The permission endpoint grants one withheld group scoped to the requested dataset. */
    async () => Response.json({user_id: 'viewer', allowed: [
      {kind: 'run_group_list', id: WITHHELD},
      {kind: 'run_group_withheld', id: WITHHELD, source_id: DATASET},
    ]}));
  assert.equal(response.status, 200);
  const {where} = (await response.json()).queries[0].ast;
  assert.match(JSON.stringify(where), /"op":"EXISTS"/);
  assert.match(JSON.stringify(where), /"parentField":\["dataset_id"\],"childField":\["dataset_id"\]/);
});

for (const source of [{datasetId: DATASET}, {customBenchmarkId: BENCHMARK}]) {
  test(`the ${Object.keys(source)[0]} list waits for a scrubbed withheld summary`, async () => {
    const db = new Database(silent, ':memory:');
    db.exec('CREATE TABLE "runGroupSummaries" ("groupId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT, "createdAt" REAL, "trialDataVisible" INTEGER, "summary" TEXT)');
    const insert = db.prepare('INSERT INTO "runGroupSummaries" VALUES (?, ?, ?, ?, ?, ?)');
    const [dataset, benchmark] = 'datasetId' in source ? [DATASET, null] : [null, BENCHMARK];
    insert.run(SAFE, dataset, benchmark, 1, 1, '{"trial_data_visible":true}');
    insert.run(UNRELATED, OTHER, null, 3, null, '{"cost_usd":6.54}');
    // Use the same existence operators as zero-cache's transformed queries.
    const delegate = Object.assign(new QueryDelegate(silent, db, schema), {enableNotExists: true});
    /** Look at actual rows yielded by the server's named query for *args*. */
    const read = async (args: {datasetId: string} | {customBenchmarkId: string}, listedGroups = [SAFE, WITHHELD, UNRELATED]) => delegate.run(
      mustGetQuery(queries, 'runGroups.forSource').fn({args, ctx: {
        userId: 'viewer', listedGroups, withheldGroupLists: [WITHHELD],
        withheldGroupSources: {[WITHHELD]: dataset ?? BENCHMARK},
      }}) as any,
    ) as Promise<{groupId: string; summary: object}[]>;
    assert.deepEqual(await read(source), []);
    assert.deepEqual((await read({datasetId: OTHER})).map(row => row.groupId), [UNRELATED]);

    insert.run(WITHHELD, dataset, benchmark, 2, null, '{"cost_usd":9.87}');
    assert.deepEqual(await read(source), []);

    db.prepare('UPDATE "runGroupSummaries" SET "trialDataVisible" = 1 WHERE "groupId" = ?').run(WITHHELD);
    assert.deepEqual(await read(source), []);

    db.prepare('UPDATE "runGroupSummaries" SET "trialDataVisible" = 0, "summary" = ? WHERE "groupId" = ?')
      .run('{"trial_data_visible":false}', WITHHELD);
    assert.deepEqual((await read(source)).map(({groupId, summary}) => ({groupId, summary})), [
      {groupId: WITHHELD, summary: {trial_data_visible: false}},
      {groupId: SAFE, summary: {trial_data_visible: true}},
    ]);
    assert.deepEqual(await read(source, []), []);
    const local = mustGetQuery(queries, 'runGroups.forSource').fn({args: source, ctx: {userId: 'viewer'}});
    const browser = new QueryDelegate(silent, db, schema);
    assert.deepEqual((await browser.run(local as any) as {groupId: string}[]).map(row => row.groupId), [WITHHELD, SAFE]);
  });
}
