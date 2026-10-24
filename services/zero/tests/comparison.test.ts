import assert from 'node:assert/strict';
import test from 'node:test';
import {comparisonArgs, comparisonRequestKey} from '../src/comparison.ts';

const benchmarkId = '00000000-0000-4000-8000-000000000001';

/** Keep the longest supported viewport inside the database's bounded key budget. */
test('the largest supported viewport fits the selection key', () => {
  assert.ok(comparisonArgs.safeParse({benchmarkId, groupId: benchmarkId, offset: 10000, partitionId: 'p'.repeat(256), revision: 'r'.repeat(256)}).success);
});

/** Reject escaped text before it reaches the unique PostgreSQL index. */
test('selection keys are bounded by serialized UTF-8 bytes', () => {
  assert.equal(comparisonArgs.safeParse({benchmarkId, partitionId: '\u0001'.repeat(256), revision: '\u0001'.repeat(256)}).success, false);
});

/** Match Python byte for byte; the sixth slot stays null for Zero images built before candidates were retired. */
test('canonical keys name the viewport and the retired candidate slot', () => {
  assert.equal(comparisonRequestKey({benchmarkId}), `["${benchmarkId}",null,null,null,0,null]`);
});

/** An older tab still sends the retired list; it is dropped, not refused. */
test('a selection still carrying candidateIds keys the same viewport', () => {
  for (const legacy of [null, ['row:a']]) {
    const parsed = comparisonArgs.parse({benchmarkId, candidateIds: legacy});
    assert.equal('candidateIds' in parsed, false);
    assert.equal(comparisonRequestKey({benchmarkId, candidateIds: legacy}), comparisonRequestKey({benchmarkId}));
  }
});

/** Only the retired candidate list is tolerated. */
test('other unknown selection fields are still refused', () => {
  assert.equal(comparisonArgs.safeParse({benchmarkId, role: 'admin'}).success, false);
});

/** Append a chosen sort exactly where Python does, leaving every unsorted key as stored. */
test('a sort joins the key only when chosen', () => {
  assert.equal(comparisonRequestKey({benchmarkId, sort: []}), `["${benchmarkId}",null,null,null,0,null]`);
  assert.equal(comparisonRequestKey({benchmarkId, sort: ['mean_score:desc', 'pass@2:asc']}),
    `["${benchmarkId}",null,null,null,0,null,["mean_score:desc","pass@2:asc"]]`);
  assert.equal(comparisonArgs.safeParse({benchmarkId, sort: ['mean_score:sideways']}).success, false);
  assert.equal('sort' in comparisonArgs.parse({benchmarkId}), false);
});
