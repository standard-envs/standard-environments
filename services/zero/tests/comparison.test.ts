import assert from 'node:assert/strict';
import test from 'node:test';
import {comparisonArgs, comparisonRequestKey} from '../src/comparison.ts';

const benchmarkId = '00000000-0000-4000-8000-000000000001';

/** Keep supported digest/run candidates inside the database's bounded key budget. */
test('all eight supported candidate IDs fit the selection key', () => {
  const candidateIds = Array.from({length: 8}, (_, index) => `row:sha256:${String(index).repeat(64)}:${benchmarkId}/run:${benchmarkId}`);
  assert.ok(comparisonArgs.safeParse({benchmarkId, groupId: benchmarkId, offset: 10000, candidateIds, partitionId: 'p'.repeat(256), revision: 'r'.repeat(256)}).success);
});

/** Reject varied multibyte text before it reaches the unique PostgreSQL index. */
test('selection keys are bounded by serialized UTF-8 bytes', () => {
  const candidateIds = Array.from({length: 8}, (_, index) => Array.from({length: 256}, (_, char) => String.fromCodePoint(0x4e00 + 256 * index + char)).join(''));
  assert.equal(comparisonArgs.safeParse({benchmarkId, candidateIds}).success, false);
  assert.equal(comparisonArgs.safeParse({benchmarkId, partitionId: '\\'.repeat(256), revision: '\\'.repeat(256), candidateIds: Array.from({length: 8}, (_, index) => `${index}${'x'.repeat(255)}`)}).success, false);
});

/** Use the same candidate ordering for BMP and supplementary Unicode on both runtimes. */
test('canonical keys use UTF-16 ordering and remove duplicate candidates', () => {
  assert.equal(comparisonRequestKey({benchmarkId, candidateIds: ['\ue000', '😀', 'a', '😀']}),
    `["${benchmarkId}",null,null,null,0,["a","😀","\ue000"]]`);
});

/** Append a chosen sort exactly where Python does, leaving every unsorted key as stored. */
test('a sort joins the key only when chosen', () => {
  assert.equal(comparisonRequestKey({benchmarkId, sort: []}), `["${benchmarkId}",null,null,null,0,null]`);
  assert.equal(comparisonRequestKey({benchmarkId, sort: ['mean_score:desc', 'pass@2:asc']}),
    `["${benchmarkId}",null,null,null,0,null,["mean_score:desc","pass@2:asc"]]`);
  assert.equal(comparisonArgs.safeParse({benchmarkId, sort: ['mean_score:sideways']}).success, false);
  assert.equal('sort' in comparisonArgs.parse({benchmarkId}), false);
});
