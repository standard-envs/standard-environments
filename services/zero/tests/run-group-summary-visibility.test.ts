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
const WITHHELD_A = 'abcdef00-0000-4000-8000-000000000005';
const WITHHELD_B = 'abcdef00-0000-4000-8000-000000000006';
const MISSING = 'abcdef00-0000-4000-8000-000000000007';
const UNRELATED = 'abcdef00-0000-4000-8000-000000000008';

test('forSource and idsForSource share one deduplicated group_lists authorization and filter ids to listedGroups',
  /** Verify transform deduplication and `ctx.listedGroups` scoping on `run_groups`. */ async () => {
    let forwarded: unknown;
    const request = new Request('http://localhost/query', {method: 'POST',
      headers: {Authorization: 'Bearer scoped-token'},
      body: JSON.stringify(['transform', [
        {id: 'q1', name: 'runGroups.forSource', args: [{datasetId: DATASET}]},
        {id: 'q2', name: 'runGroups.idsForSource', args: [{datasetId: DATASET}]},
      ]])});
    const response = await handleRequest(request, 'https://api.example.test',
      /** Authorize one safe and two withheld groups for the requested dataset. */
      async (_url, init) => {
        forwarded = JSON.parse(String(init?.body));
        return Response.json({user_id: 'viewer', allowed: [
          {kind: 'run_group_list', id: SAFE},
          {kind: 'run_group_list', id: WITHHELD_A},
          {kind: 'run_group_list', id: WITHHELD_B},
          {kind: 'run_group_withheld', id: WITHHELD_A},
          {kind: 'run_group_withheld', id: WITHHELD_B},
        ]});
      });
    assert.equal(response.status, 200);
    assert.deepEqual(forwarded, {resources: [], group_lists: [{datasetId: DATASET}]});
    const [forSourceAst, idsAst] = (await response.json()).queries.map((q: {ast: any}) => q.ast);
    assert.equal(forSourceAst.table, 'run_group_summaries');
    assert.equal(idsAst.table, 'run_groups');
    assert.match(JSON.stringify(idsAst.where), new RegExp(SAFE));
    assert.match(JSON.stringify(idsAst.where), new RegExp(WITHHELD_A));
    assert.match(JSON.stringify(idsAst.where), new RegExp(WITHHELD_B));
    assert.doesNotMatch(JSON.stringify(idsAst.where), new RegExp(UNRELATED));
  });

for (const source of [{datasetId: DATASET}, {customBenchmarkId: BENCHMARK}]) {
  test(`the ${Object.keys(source)[0]} id list exposes unscrubbed peers and missing summaries until all rows are ready`,
    /** Verify multiple withheld peers, missing summaries, denial, and mixed-case UUIDs. */ async () => {
      const db = new Database(silent, ':memory:');
      db.exec('CREATE TABLE "runGroups" ("groupId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT)');
      db.exec('CREATE TABLE "runGroupSummaries" ("groupId" TEXT PRIMARY KEY, "datasetId" TEXT, "customBenchmarkId" TEXT, "createdAt" REAL, "trialDataVisible" INTEGER, "summary" TEXT)');
      const insertGroup = db.prepare('INSERT INTO "runGroups" VALUES (?, ?, ?)');
      const insertSummary = db.prepare('INSERT INTO "runGroupSummaries" VALUES (?, ?, ?, ?, ?, ?)');
      const [dataset, benchmark] = 'datasetId' in source ? [DATASET, null] : [null, BENCHMARK];
      insertGroup.run(SAFE, dataset, benchmark);
      insertGroup.run(WITHHELD_A, dataset, benchmark);
      insertGroup.run(WITHHELD_B, dataset, benchmark);
      insertGroup.run(MISSING, dataset, benchmark);
      insertGroup.run(UNRELATED, OTHER, null);
      insertSummary.run(SAFE, dataset, benchmark, 1, 1, '{"trial_data_visible":true}');
      insertSummary.run(UNRELATED, OTHER, null, 5, null, '{"cost_usd":6.54}');
      const delegate = Object.assign(new QueryDelegate(silent, db, schema), {enableNotExists: true});
      const allListed = [SAFE, WITHHELD_A, WITHHELD_B, MISSING];

      /** Evaluate server `forSource` against the replica. */
      const readRows = async (args: {datasetId: string} | {customBenchmarkId: string}, listedGroups = allListed) => delegate.run(
        mustGetQuery(queries, 'runGroups.forSource').fn({args, ctx: {
          userId: 'viewer', listedGroups, withheldGroupLists: [WITHHELD_A, WITHHELD_B],
        }}) as any,
      ) as Promise<{groupId: string; summary: object}[]>;
      /** Evaluate server `idsForSource` against the replica. */
      const readIds = async (args: {datasetId: string} | {customBenchmarkId: string}, listedGroups = allListed) => delegate.run(
        mustGetQuery(queries, 'runGroups.idsForSource').fn({args, ctx: {
          userId: 'viewer', listedGroups, withheldGroupLists: [WITHHELD_A, WITHHELD_B],
        }}) as any,
      ) as Promise<{groupId: string}[]>;

      // Unscrubbed withheld peers and summary-less MISSING are in idsForSource, absent from forSource.
      assert.deepEqual((await readIds(source)).map(row => row.groupId).sort(), [...allListed].sort());
      assert.deepEqual((await readRows(source)).map(row => row.groupId), [SAFE]);

      // Unscrubbed summaries (null or true) stay omitted from forSource.
      insertSummary.run(WITHHELD_A, dataset, benchmark, 2, null, '{"cost_usd":9.87}');
      insertSummary.run(WITHHELD_B, dataset, benchmark, 3, 1, '{"cost_usd":4.32}');
      assert.deepEqual((await readRows(source)).map(row => row.groupId), [SAFE]);

      // Scrubbing only one of two withheld peers still leaves WITHHELD_B missing from forSource.
      db.prepare('UPDATE "runGroupSummaries" SET "trialDataVisible" = 0, "summary" = ? WHERE "groupId" = ?')
        .run('{"trial_data_visible":false}', WITHHELD_A);
      assert.deepEqual((await readRows(source)).map(row => row.groupId), [WITHHELD_A, SAFE]);

      // Once BOTH withheld peers are scrubbed and MISSING gains its summary, forSource covers all listed ids.
      db.prepare('UPDATE "runGroupSummaries" SET "trialDataVisible" = 0, "summary" = ? WHERE "groupId" = ?')
        .run('{"trial_data_visible":false}', WITHHELD_B);
      insertSummary.run(MISSING, dataset, benchmark, 4, 1, '{"trial_data_visible":true}');
      assert.deepEqual((await readRows(source)).map(({groupId, summary}) => ({groupId, summary})), [
        {groupId: MISSING, summary: {trial_data_visible: true}},
        {groupId: WITHHELD_B, summary: {trial_data_visible: false}},
        {groupId: WITHHELD_A, summary: {trial_data_visible: false}},
        {groupId: SAFE, summary: {trial_data_visible: true}},
      ]);

      // Denied reader (empty listedGroups) receives no ids and no summaries.
      assert.deepEqual(await readIds(source, []), []);
      assert.deepEqual(await readRows(source, []), []);

      // Mixed-case source UUID matches zero rows in SQLite, never an incomplete list (Gitar thread).
      const upper = 'datasetId' in source ? {datasetId: DATASET.toUpperCase()} : {customBenchmarkId: BENCHMARK.toUpperCase()};
      assert.deepEqual(await readRows(upper), []);
      assert.deepEqual(await readIds(upper), []);
    });
}
