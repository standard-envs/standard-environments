import assert from 'node:assert/strict';
import {test} from 'node:test';
import {storageEnvironment} from '../src/config.ts';

test('SQLite spill files use the same disk directory as operator databases', () => {
  const environment = storageEnvironment('/data/operators-test');
  assert.equal(environment.SQLITE_TMPDIR, environment.ZERO_STORAGE_DB_TMP_DIR);
  assert.equal(environment.TMPDIR, environment.SQLITE_TMPDIR);
  assert.equal(environment.SQLITE_TMPDIR, '/data/operators-test');
});
