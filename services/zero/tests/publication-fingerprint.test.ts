import assert from 'node:assert/strict';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test, {type TestContext} from 'node:test';
import postgres from 'postgres';
import {FINGERPRINT_FILE, fingerprint, readPublication, reconcileReplica, type PublicationRow} from '../src/publication-fingerprint.ts';

// pg_publication_tables rows as Postgres returned them for ge_zero_display before and after #1141.
const before: PublicationRow[] = [
  {tablename: 'tasks', attnames: ['task_id', 'org', 'name']},
  {tablename: 'run_groups', attnames: ['group_id', 'created_at']},
];
const after: PublicationRow[] = [...before, {tablename: 'analysis_files', attnames: ['analysis_id', 'path', 'digest', 'size_bytes', 'narrative']}];

test('the fingerprint ignores listing order and changes with the table set or columns', () => {
  assert.equal(fingerprint(before), fingerprint([...before].reverse()));
  assert.equal(fingerprint(before), fingerprint([{tablename: 'tasks', attnames: ['name', 'org', 'task_id']}, before[1]]));
  assert.notEqual(fingerprint(before), fingerprint(after));
  assert.notEqual(fingerprint(before), fingerprint([{tablename: 'tasks', attnames: ['task_id', 'org']}, before[1]]));
});

test('a replica built for another table set is deleted; a matching one is kept', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-replica-'));
  t.after(() => rm(directory, {recursive: true, force: true}));
  const replica = join(directory, 'replica.db');
  /** Put a replica and its WAL files on disk, as Zero leaves them. */
  const write = () => Promise.all([replica, replica + '-wal', replica + '-shm'].map(file => writeFile(file, 'x')));
  await write();
  assert.equal(await reconcileReplica(replica, fingerprint(before)), 'reset', 'no fingerprint yet: contents unknown');
  assert.equal(existsSync(replica) || existsSync(replica + '-wal') || existsSync(replica + '-shm'), false);
  await write();
  assert.equal(await reconcileReplica(replica, fingerprint(before)), 'kept');
  assert.equal(existsSync(replica), true);
  assert.equal(await reconcileReplica(replica, fingerprint(after)), 'reset');
  assert.equal(existsSync(replica), false);
  assert.equal((await readFile(join(directory, FINGERPRINT_FILE), 'utf8')).trim(), fingerprint(after));
});

/** Reset a legacy fingerprint once, then keep the replica for an unchanged generation. */
async function verifyLegacyMarker(t: TestContext) {
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-legacy-'));
  t.after(/** Remove the legacy replica fixture. */ () => rm(directory, {recursive: true, force: true}));
  const replica = join(directory, 'replica.db');
  const old = fingerprint(before);
  const current = `${old}:0`;
  await writeFile(join(directory, FINGERPRINT_FILE), old);
  await writeFile(replica, 'x');
  assert.equal(await reconcileReplica(replica, current), 'reset');
  await writeFile(replica, 'x');
  assert.equal(await reconcileReplica(replica, current), 'kept');
}
test('legacy markers reset once and stable generations keep the replica', verifyLegacyMarker);

test('the publication is read from a real database as Postgres reports it', async t => {
  const url = process.env.ZERO_TEST_DATABASE_URL ?? 'postgresql://ge:ge@localhost:5432/ge_test_zero_rollout';
  const name = `ge_zero_fp_test_${process.pid}`;
  const table = `ge_zero_fp_probe_${process.pid}`;
  const admin = postgres(url, {max: 1, connect_timeout: 3});
  try {
    await admin`SELECT 1`;
  } catch {
    await admin.end({timeout: 1});
    t.skip('no ge_test database reachable');
    return;
  }
  t.after(async () => {
    await admin.unsafe(`DROP PUBLICATION IF EXISTS ${name}`);
    await admin.unsafe(`DROP TABLE IF EXISTS ${table}`);
    await admin.end({timeout: 5});
  });
  await admin.unsafe(`CREATE TABLE IF NOT EXISTS ${table} (a int primary key, b int, c int)`);
  await admin.unsafe(`CREATE PUBLICATION ${name} FOR TABLE ${table} (a, b)`);
  const first = await readPublication(name, {url});
  assert.deepEqual(first, [{tablename: table, attnames: ['a', 'b']}]);
  await admin.unsafe(`ALTER PUBLICATION ${name} SET TABLE ${table} (a, b, c)`);
  assert.notEqual(fingerprint(await readPublication(name, {url})), fingerprint(first));
});
