import assert from 'node:assert/strict';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {FINGERPRINT_FILE, reconcileReplica} from '../src/publication-fingerprint.ts';

test('a replica built at another generation is deleted; one at the same generation is kept', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-replica-'));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const replica = join(directory, 'replica.db');
  /** Put a replica and its WAL files on disk, as Zero leaves them. */
  const write = () => Promise.all([replica, replica + '-wal', replica + '-shm'].map(file => writeFile(file, 'x')));
  await write();
  assert.equal(await reconcileReplica(replica, '4'), 'reset', 'no marker yet: contents unknown');
  assert.equal(existsSync(replica) || existsSync(replica + '-wal') || existsSync(replica + '-shm'), false);
  await write();
  assert.equal(await reconcileReplica(replica, '4'), 'kept');
  assert.equal(existsSync(replica), true);
  assert.equal(await reconcileReplica(replica, '5'), 'reset');
  assert.equal(existsSync(replica), false);
  assert.equal((await readFile(join(directory, FINGERPRINT_FILE), 'utf8')).trim(), '5');
});

const DIGEST = 'ab'.repeat(32);
for (const [marker, outcome] of [[`${DIGEST}:4`, 'kept'], [`${DIGEST}:3`, 'reset'], [DIGEST, 'reset']] as const) {
  test(`an earlier release's marker ending ${marker.slice(-4)} leaves the replica ${outcome}`, async t => {
    const directory = await mkdtemp(join(tmpdir(), 'ge-zero-legacy-'));
    t.after(() => rm(directory, {recursive: true, force: true}));
    const replica = join(directory, 'replica.db');
    await writeFile(join(directory, FINGERPRINT_FILE), `${marker}\n`);
    await writeFile(replica, 'x');
    assert.equal(await reconcileReplica(replica, '4'), outcome);
    assert.equal(existsSync(replica), outcome === 'kept');
  });
}
