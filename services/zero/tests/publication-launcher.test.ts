import assert from 'node:assert/strict';
import {spawn, type ChildProcessWithoutNullStreams} from 'node:child_process';
import {existsSync} from 'node:fs';
import {mkdtemp, readFile, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createInterface} from 'node:readline';
import {once} from 'node:events';
import test from 'node:test';
import postgres from 'postgres';

/** Fail an event wait at a bounded deadline. */
async function deadline<T>(promise: Promise<T>): Promise<T> {
  let timer: ReturnType<typeof setTimeout>;
  try {
    return await Promise.race([promise, new Promise<never>(/** Install the deadline. */ (_resolve, reject) => {
      timer = setTimeout(/** Reject an event that did not arrive. */ () => reject(new Error('launcher event deadline')), 5000);
    })]);
  } finally {clearTimeout(timer!);}
}

/** Observe ordered output without polling the launcher. */
async function nextLine(lines: AsyncIterableIterator<string>, expected: string): Promise<void> {
  for (;;) {
    const line = await deadline(lines.next());
    if (line.done) throw new Error(`launcher ended before ${expected}`);
    if (line.value.includes(expected)) return;
  }
}

/** Exercise the real launcher with a committed wake and fake managed children. */
async function verifyLauncher(t: import('node:test').TestContext) {
  const url = process.env.ZERO_TEST_DATABASE_URL;
  if (!url) {t.skip('ZERO_TEST_DATABASE_URL must name an owned ge_test database'); return;}
  assert.match(new URL(url).pathname, /^\/ge_test/);
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-launcher-'));
  const replica = join(directory, 'replica.db');
  const preload = join(directory, 'preload.mjs');
  const appName = `ge_zero_launcher_${process.pid}`;
  const sql = postgres(url, {max: 1, onnotice: /** Ignore fixture notices. */ () => {}});
  const processes: ChildProcessWithoutNullStreams[] = [];
  t.after(/** Release launchers and the isolated publication fixture. */ async () => {
    for (const child of processes) if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
    await Promise.allSettled(processes.map(/** Join any still-running launcher. */ child => child.exitCode === null && child.signalCode === null ? once(child, 'exit') : Promise.resolve()));
    await sql`DROP PUBLICATION IF EXISTS ge_zero_display`;
    await sql`DROP TABLE IF EXISTS ge_zero_launcher_probe`;
    await sql.end({timeout: 5});
    await rm(directory, {recursive: true, force: true});
  });
  await sql`DROP PUBLICATION IF EXISTS ge_zero_display`;
  await sql`CREATE TABLE ge_zero_launcher_probe (a int primary key, b int)`;
  await sql`CREATE PUBLICATION ge_zero_display FOR TABLE ge_zero_launcher_probe (a)`;
  await sql`INSERT INTO zero_publication_revisions VALUES ('ge_zero_display', 0) ON CONFLICT (name) DO UPDATE SET generation = 0`;
  await writeFile(preload, `import child from 'node:child_process';\nimport {syncBuiltinESMExports} from 'node:module';\nconst spawn = child.spawn;\nchild.spawn = /** Start an inert managed child. */ (_command, _args, options) => spawn(process.execPath, ['-e', ${JSON.stringify("process.on('SIGTERM',/** Record shutdown before exiting. */ ()=>{console.log('FAKE_STOP');setTimeout(/** Finish the child shutdown. */ ()=>process.exit(0),1000)});console.log('FAKE_READY');setInterval(/** Keep the fixture alive. */ ()=>{},10000)")}], options);\nsyncBuiltinESMExports();\n`);
  /** Start the unmodified launcher with local PostgreSQL and inert children. */
  function launch() {
    const child = spawn(process.execPath, ['--experimental-strip-types', '--import', preload, new URL('../src/launcher.ts', import.meta.url).pathname], {
      env: {...process.env, GE_API_CLOUD_SQL_INSTANCE: '', ZERO_UPSTREAM_DB: url!, ZERO_REPLICA_FILE: replica, PGAPPNAME: appName},
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    processes.push(child);
    const lines = createInterface({input: child.stdout})[Symbol.asyncIterator]();
    return {child, lines};
  }
  const first = launch();
  await nextLine(first.lines, 'FAKE_READY');
  await nextLine(first.lines, 'FAKE_READY');
  const initialListeners = await sql<{count: string}[]>`SELECT count(*)::text AS count FROM pg_stat_activity WHERE application_name = ${appName} AND query ILIKE 'listen %'`;
  assert.equal(initialListeners[0].count, '1', 'the running launcher holds its listener');
  await writeFile(replica, 'old replica');
  const before = await readFile(join(directory, 'published.fingerprint'), 'utf8');
  await sql.begin(/** Commit a changed publication and its durable wake. */ async tx => {
    await tx`ALTER PUBLICATION ge_zero_display SET TABLE ge_zero_launcher_probe (a, b)`;
    await tx`UPDATE zero_publication_revisions SET generation = generation + 1 WHERE name = 'ge_zero_display'`;
    await tx`SELECT pg_notify('ge_zero_publication_changed', 'ge_zero_display')`;
  });
  await nextLine(first.lines, 'FAKE_STOP');
  assert.equal(first.child.exitCode, null, 'the launcher still waits for its child');
  const listeners = await sql<{count: string}[]>`SELECT count(*)::text AS count FROM pg_stat_activity WHERE application_name = ${appName} AND query ILIKE 'listen %'`;
  assert.equal(listeners[0].count, '0', 'listener closes before managed children stop');
  const [exit] = await deadline(once(first.child, 'exit'));
  assert.equal(exit, 1);
  const second = launch();
  await nextLine(second.lines, 'FAKE_READY');
  await nextLine(second.lines, 'FAKE_READY');
  assert.equal(existsSync(replica), false, 'restart discards the stale replica');
  assert.notEqual(await readFile(join(directory, 'published.fingerprint'), 'utf8'), before);
  second.child.kill('SIGTERM');
  const [stopped] = await deadline(once(second.child, 'exit'));
  assert.equal(stopped, 0);
}
test('committed publication change stops the launcher and startup reconciles its replica', verifyLauncher);
