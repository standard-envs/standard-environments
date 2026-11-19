import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {transportEnvironment} from '../src/config.ts';

test('zero-cache deflates its WebSocket frames at level 3 unless the operator says otherwise', () => {
  const environment = transportEnvironment({});
  assert.equal(environment.ZERO_WEBSOCKET_COMPRESSION, 'true');
  assert.deepEqual(JSON.parse(environment.ZERO_WEBSOCKET_COMPRESSION_OPTIONS!), {zlibDeflateOptions: {level: 3}});
});

test('an operator value for compression or its options wins over the default', () => {
  const off = transportEnvironment({ZERO_WEBSOCKET_COMPRESSION: 'false'});
  assert.equal(off.ZERO_WEBSOCKET_COMPRESSION, 'false');
  const tuned = transportEnvironment({ZERO_WEBSOCKET_COMPRESSION_OPTIONS: '{"zlibDeflateOptions":{"level":1}}'});
  assert.equal(tuned.ZERO_WEBSOCKET_COMPRESSION_OPTIONS, '{"zlibDeflateOptions":{"level":1}}');
  assert.equal(tuned.ZERO_WEBSOCKET_COMPRESSION, 'true');
});

test('the launcher gives zero-cache the transport environment', () => {
  const source = readFileSync(new URL('../src/launcher.ts', import.meta.url), 'utf8');
  assert.match(source, /\.\.\.transportEnvironment\(process\.env\)/);
});
