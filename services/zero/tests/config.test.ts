import assert from 'node:assert/strict';
import test from 'node:test';
import {queryServerPort, replicaDirectory} from '../src/config.ts';

test('query listener avoids the real cache and change-streamer port collision', () => {
  assert.equal(queryServerPort({}), 4870);
  assert.throws(() => queryServerPort({GE_ZERO_QUERY_PORT: '4849'}), /distinct/);
  assert.throws(() => queryServerPort({GE_ZERO_QUERY_PORT: '4848'}), /distinct/);
  assert.equal(queryServerPort({GE_ZERO_QUERY_PORT: '4890'}), 4890);
  assert.throws(() => queryServerPort({ZERO_PORT: '4870'}), /distinct/);
});

test('operator storage requires a configured writable replica directory', () => {
  assert.throws(() => replicaDirectory({}), /ZERO_REPLICA_FILE/);
  assert.equal(replicaDirectory({ZERO_REPLICA_FILE: '/data/replica.db'}), '/data');
});
