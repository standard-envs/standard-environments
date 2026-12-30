import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});
/** A published benchmark, the viewer's own, a stranger's, and one whose page has no key row yet; each id names the owner, its board and its page version. */
const OPEN = 'abcdef00-0000-4000-8000-000000000041';
const OWN = 'abcdef00-0000-4000-8000-000000000042';
const CLOSED = 'abcdef00-0000-4000-8000-000000000043';
const UNKEYED = 'abcdef00-0000-4000-8000-000000000044';
/** A page version an earlier build of a row stored, whose key rows a later store drops. */
const OLD = 'abcdef00-0000-4000-8000-000000000049';
const GROUP = 'abcdef00-0000-4000-8000-00000000004a';
/** Each page's stored keys, as `page_keys.py` writes them. */
const HELD: Record<string, string[]> = {
  [OPEN]: ['user:owner', `bench:${OPEN}`, 'bench:open', 'audience:evidence'],
  [OWN]: ['user:viewer', `bench:${OWN}`, 'audience:evidence'],
  [CLOSED]: ['user:stranger'],
};
const EVERY = [OPEN, OWN, CLOSED, UNKEYED];
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', 'bench:open'];
/** The columns every stored-page table publishes after its owner columns. */
const STORED = '"boardId" TEXT, "pageId" TEXT, "page" TEXT, "pageOrders" TEXT, "scoresUpdating" INTEGER, "scoresStale" INTEGER, "computedAt" REAL';
/** Each page query with its replica table, that table's owner columns, and the arguments naming *id*'s page. */
const PAGES: [string, string, string[], (id: string) => Record<string, unknown>][] = [
  ['leaderboards.page', 'leaderboardPages', ['benchmarkId', 'groupId', 'partitionId', 'groupPosition', 'isDefault'],
    /** The benchmark's first group and default partition. */ id => ({benchmarkId: id, groupId: null, partitionId: null})],
  ['leaderboards.datasetPage', 'datasetLeaderboardPages', ['datasetId', 'groupId', 'partitionId'],
    /** The dataset's one group. */ id => ({datasetId: id, groupId: GROUP, partitionId: null})],
  ['leaderboards.modelPage', 'modelLeaderboardPages', ['settingsId'], /** The benchmark setup. */ id => ({settingsId: id})],
  ['leaderboards.datasetModelPage', 'datasetModelLeaderboardPages', ['settingsId'], /** The dataset setup. */ id => ({settingsId: id})],
];
/** A row's owner values in *columns*' order: its own id, the one group, the default partition at position 0. */
const OWNER: Record<string, (id: string) => unknown> = {
  benchmarkId: /** The row's own id. */ id => id, datasetId: /** The row's own id. */ id => id, settingsId: /** The row's own id. */ id => id,
  groupId: /** The one group. */ () => GROUP, partitionId: /** The default partition. */ () => 'p',
  groupPosition: /** The first position. */ () => 0, isDefault: /** The default group. */ () => 1,
};
/** A column name quoted for SQLite. */
const quoted = (column: string): string => `"${column}"`;
/** The evidence part of *id*'s page version, stored on the board of the same id. */
const evidence = (id: string, version = id): string => JSON.stringify(['pageEvidence', version, 'row']);

/** An in-memory replica of the four page tables, the board parts and the page keys under the schema's own names, every table holding a page per id. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  for (const [, table, columns] of PAGES) {
    const key = (schema.tables as Record<string, {primaryKey: readonly string[]}>)[table].primaryKey.map(quoted).join(', ');
    db.exec(`CREATE TABLE "${table}" (${columns.map(quoted).join(', ')}, ${STORED}, PRIMARY KEY (${key}))`);
    for (const id of EVERY) {
      db.prepare(`INSERT INTO "${table}" VALUES (${columns.map(/** One bind per owner column. */ () => '?').join(', ')}, ?, ?, '{}', '{}', 0, 0, 1)`)
        .run(...columns.map(/** The row's value of that owner column. */ column => OWNER[column](id) as string | number), id, id);
    }
  }
  db.exec('CREATE TABLE "analyzeBoardParts" ("boardId" TEXT, "part" TEXT, "digest" TEXT, "content" TEXT, PRIMARY KEY ("boardId", "part"))');
  db.exec('CREATE TABLE "analyzePageKeys" ("boardId" TEXT, "pageId" TEXT, "key" TEXT, PRIMARY KEY ("boardId", "pageId", "key"))');
  for (const id of EVERY) db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(id, evidence(id), 'd', '{}');
  for (const [id, keys] of Object.entries(HELD)) for (const key of keys) db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(id, id, key);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** What query *name* gives a viewer holding *keys* for *args*: a page row, an evidence row list; no keys is a client's own evaluation. */
async function read(delegate: QueryDelegate, name: string, args: Record<string, unknown>, keys?: string[]): Promise<unknown> {
  return delegate.run(mustGetQuery(queries, name).fn({args: args as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
}

/** The ids out of every one whose page query *name* gives a viewer holding *keys*. */
async function opened(delegate: QueryDelegate, name: string, selection: (id: string) => Record<string, unknown>, keys?: string[]): Promise<string[]> {
  const given: string[] = [];
  for (const id of EVERY) if (await read(delegate, name, selection(id), keys)) given.push(id);
  return given;
}

/** The ids out of every one whose evidence part a viewer holding *keys* is given. */
async function evidenced(delegate: QueryDelegate, keys?: string[], version?: string): Promise<string[]> {
  const given: string[] = [];
  for (const id of EVERY) {
    const args = {page: {benchmarkId: id, groupId: null, partitionId: null}, pageId: version ?? id, boardId: id, part: evidence(id, version)};
    if ((await read(delegate, 'leaderboards.evidence', args, keys) as unknown[]).length) given.push(id);
  }
  return given;
}

for (const [name, , , selection] of PAGES) {
  /** The stored keys are the whole grant: a page is given when its version holds one of the viewer's keys. */
  test(`${name} gives a page holding one of the viewer's keys and no other`, /** The viewer, an operator and a signed-out list. */ async () => {
    const {delegate} = replica();
    assert.deepEqual(await opened(delegate, name, selection, VIEWER), [OPEN, OWN]);
    assert.deepEqual(await opened(delegate, name, selection, ['audience:public', 'audience:signed_in', 'audience:evidence', 'user:operator']), [OPEN, OWN]);
    assert.deepEqual(await opened(delegate, name, selection, ['audience:public']), []);
  });

  /** A rebuild stores a new page version, which nobody reads through the keys its earlier version held. */
  test(`${name} gives no page whose stored version differs from the one its key rows name`, /** Move one row to a version with no key. */ async () => {
    const {db, delegate} = replica();
    const [, table, columns] = PAGES.find(/** This query's row. */ row => row[0] === name)!;
    db.prepare(`UPDATE "${table}" SET "pageId" = ? WHERE "${columns[0]}" = ?`).run(OLD, OWN);
    assert.deepEqual(await opened(delegate, name, selection, VIEWER), [OPEN]);
    db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(OWN, OLD, 'user:viewer');
    assert.deepEqual(await opened(delegate, name, selection, VIEWER), [OPEN, OWN]);
  });

  /** A page id hashes no table, so two boards' rows can share one; a key opens only the row of its own board. */
  test(`${name} gives no page through a key another board stores for the same page id`, /** A public key on another board's row. */ async () => {
    const {db, delegate} = replica();
    db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(OPEN, CLOSED, 'bench:open');
    assert.deepEqual(await opened(delegate, name, selection, VIEWER), [OPEN, OWN]);
  });

  /** The client holds no keys, so its own evaluation must not drop a page the server already synced. */
  test(`a client evaluating ${name} without keys keeps every synced page`, /** No key list in the context. */ async () => {
    const {delegate} = replica();
    assert.deepEqual(await opened(delegate, name, selection), EVERY);
  });
}

/** A key the database removes closes the page at the next evaluation, and a key it adds opens one. */
test('a page follows its key rows as they change', /** One key row removed, one added. */ async () => {
  const {db, delegate} = replica();
  const [name, , , selection] = PAGES[0];
  db.prepare('DELETE FROM "analyzePageKeys" WHERE "pageId" = ? AND "key" = ?').run(OPEN, 'bench:open');
  db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(CLOSED, CLOSED, 'user:viewer');
  assert.deepEqual(await opened(delegate, name, selection, VIEWER), [OWN, CLOSED]);
});

/** An evidence part is given through the keys of the page version its name carries, on its own board. */
test('an evidence part is given for a page version holding one of the viewer\'s keys and for no other', /** A viewer with keys, one with a key no page holds, and a client with none. */ async () => {
  const {delegate} = replica();
  assert.deepEqual(await evidenced(delegate, VIEWER), [OPEN, OWN]);
  assert.deepEqual(await evidenced(delegate, ['audience:public']), []);
  assert.deepEqual(await evidenced(delegate), EVERY);
});

/** A key row of another page version of the same board, or of the same version on another board, opens nothing. */
test('an evidence part is not given through another page version\'s or another board\'s keys', /** Evidence of an older page version on every board, keyed on one. */ async () => {
  const {db, delegate} = replica();
  for (const id of EVERY) db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(id, evidence(id, OLD), 'd', '{}');
  assert.deepEqual(await evidenced(delegate, VIEWER, OLD), []);
  db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(OPEN, OLD, 'user:viewer');
  assert.deepEqual(await evidenced(delegate, VIEWER, OLD), [OPEN]);
});

test('batch evidence follows the last matching page key and agrees with single reads', async () => {
  const {db, delegate} = replica();
  const args = {page: {benchmarkId: OWN}, boardId: OWN, pageId: OWN};
  const parts = [evidence(OWN), JSON.stringify(['pageEvidence', OWN, 'second'])];
  db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(OWN, parts[1], 'd', '[]');
  db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(OWN, JSON.stringify(['pageEvidence', OWN, 'third']), 'd', '[]');
  db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(OPEN, OWN, 'user:viewer');
  db.prepare('INSERT INTO "analyzePageKeys" VALUES (?, ?, ?)').run(OWN, OLD, 'user:viewer');
  const keys = [...VIEWER, `bench:${OWN}`];
  /** Names visible to this viewer for the requested rows. */
  const batch = async (held?: string[]) => (await read(delegate, 'leaderboards.evidenceParts', {...args, parts}, held) as {part: string}[])
    .map(row => row.part).sort();
  const singles = await Promise.all(parts.map(part => read(delegate, 'leaderboards.evidence', {...args, part}, keys)));
  assert.deepEqual(await batch(keys), (singles.flat() as {part: string}[]).map(row => row.part).sort());
  assert.deepEqual(await batch(['audience:public']), []);
  const remove = db.prepare('DELETE FROM "analyzePageKeys" WHERE "boardId" = ? AND "pageId" = ? AND "key" = ?');
  remove.run(OWN, OWN, 'user:viewer');
  assert.deepEqual(await batch(keys), [...parts].sort());
  remove.run(OWN, OWN, `bench:${OWN}`);
  assert.deepEqual(await batch(keys), []);
  assert.deepEqual(await batch(), [...parts].sort());
});
