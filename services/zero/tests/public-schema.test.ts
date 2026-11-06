import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';

test('the landing page and the query server read one public schema', () => {
  const server = readFileSync(new URL('../src/public-schema.ts', import.meta.url), 'utf8');
  const landing = readFileSync(new URL('../../../landing/src/lib/public-benchmark/schema.ts', import.meta.url), 'utf8');
  assert.equal(landing, server);
});
