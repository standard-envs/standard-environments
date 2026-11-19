import assert from 'node:assert/strict';
import {test} from 'node:test';
import {transportEnvironment, zeroEnvironment} from '../src/config.ts';

test('zero-cache deflates its WebSocket frames at level 3 unless the operator says otherwise', /** Check the defaults of an empty environment. */ () => {
  const environment = transportEnvironment({});
  assert.equal(environment.ZERO_WEBSOCKET_COMPRESSION, 'true');
  assert.deepEqual(JSON.parse(environment.ZERO_WEBSOCKET_COMPRESSION_OPTIONS!), {zlibDeflateOptions: {level: 3}});
});

test('an operator value for compression or its options wins over the default', /** Check each variable's override on its own. */ () => {
  const off = transportEnvironment({ZERO_WEBSOCKET_COMPRESSION: 'false'});
  assert.equal(off.ZERO_WEBSOCKET_COMPRESSION, 'false');
  const tuned = transportEnvironment({ZERO_WEBSOCKET_COMPRESSION_OPTIONS: '{"zlibDeflateOptions":{"level":1}}'});
  assert.equal(tuned.ZERO_WEBSOCKET_COMPRESSION_OPTIONS, '{"zlibDeflateOptions":{"level":1}}');
  assert.equal(tuned.ZERO_WEBSOCKET_COMPRESSION, 'true');
});

test('the environment both Zero children start with carries the defaults and keeps the operator values', /** Check the launcher's whole environment. */ () => {
  const defaults = zeroEnvironment({ZERO_UPSTREAM_DB: 'postgresql://localhost/ge_test'}, '/data/operators', 4912);
  assert.equal(defaults.ZERO_WEBSOCKET_COMPRESSION, 'true');
  assert.deepEqual(JSON.parse(defaults.ZERO_WEBSOCKET_COMPRESSION_OPTIONS!), {zlibDeflateOptions: {level: 3}});
  assert.equal(defaults.ZERO_UPSTREAM_DB, 'postgresql://localhost/ge_test');
  assert.equal(defaults.ZERO_QUERY_URL, 'http://127.0.0.1:4912/query');
  assert.equal(defaults.ZERO_MUTATE_URL, 'http://127.0.0.1:4912/disabled');
  const operator = zeroEnvironment({ZERO_WEBSOCKET_COMPRESSION: 'false', ZERO_WEBSOCKET_COMPRESSION_OPTIONS: '{"zlibDeflateOptions":{"level":1}}'}, '/data/operators', 4870);
  assert.equal(operator.ZERO_WEBSOCKET_COMPRESSION, 'false');
  assert.equal(operator.ZERO_WEBSOCKET_COMPRESSION_OPTIONS, '{"zlibDeflateOptions":{"level":1}}');
});
