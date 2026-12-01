import assert from 'node:assert/strict';
import test from 'node:test';
import {queryServerPort, replicaDirectory, zeroEnvironment} from '../src/config.ts';

test('query listener avoids the real cache and change-streamer port collision', () => {
  assert.equal(queryServerPort({}), 4870);
  assert.throws(() => queryServerPort({GE_ZERO_QUERY_PORT: '4849'}), /distinct/);
  assert.throws(() => queryServerPort({GE_ZERO_QUERY_PORT: '4848'}), /distinct/);
  assert.equal(queryServerPort({GE_ZERO_QUERY_PORT: '4890'}), 4890);
  assert.throws(() => queryServerPort({ZERO_PORT: '4870'}), /distinct/);
});

/** A changed permission list reaches an open view by event, so the launcher shortens neither of zero-cache's auth intervals. */
test('the launcher sets neither auth interval', () => {
  const environment = zeroEnvironment({ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test'}, '/data/operators', 4870);
  assert.deepEqual(Object.keys(environment).filter(name => name.startsWith('ZERO_AUTH_')), []);
});

/** An interval left in the operator's environment would bring the timer back, so neither name passes through; the secret does. */
test('the launcher drops an auth interval the operator environment carries', () => {
  const environment = zeroEnvironment({ZERO_AUTH_SECRET: 'kept', ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5',
    ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5'}, '/data/operators', 4870);
  assert.deepEqual(Object.keys(environment).filter(name => name.startsWith('ZERO_AUTH_')), ['ZERO_AUTH_SECRET']);
});

test('operator storage requires a configured writable replica directory', () => {
  assert.throws(() => replicaDirectory({}), /ZERO_REPLICA_FILE/);
  assert.equal(replicaDirectory({ZERO_REPLICA_FILE: '/data/replica.db'}), '/data');
});
