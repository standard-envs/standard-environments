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
/** A public dataset's board, the viewer's own benchmark board, a stranger's benchmark board, one operators alone read, and one with no key row yet. */
const OPEN = 'abcdef00-0000-4000-8000-000000000031';
const OWN = 'abcdef00-0000-4000-8000-000000000032';
const CLOSED = 'abcdef00-0000-4000-8000-000000000033';
const OPERATORS = 'abcdef00-0000-4000-8000-000000000034';
const UNKEYED = 'abcdef00-0000-4000-8000-000000000035';
/** Each board's stored keys, as `board_keys.py` writes them: a custom benchmark's board holds its owner's key and no other. */
const HELD: Record<string, string[]> = {
  [OPEN]: ['audience:evidence', 'audience:signed_in'],
  [OWN]: ['user:viewer'],
  [CLOSED]: ['user:stranger'],
  [OPERATORS]: ['audience:evidence'],
};
const EVERY = [OPEN, OWN, CLOSED, OPERATORS, UNKEYED];
const VIEWER = ['audience:public', 'audience:signed_in', 'user:viewer', 'bench:open'];
/** A board's document parts, and one evidence part the board query never carries. */
const PARTS = ['["columns"]', '["stale"]'];
const EVIDENCE = '["pageEvidence","page","cell"]';
/** A run group's compact cell values, which a page asks for apart from the document. */
const VALUES = '["task_values", "c1"]';

/** An in-memory replica of the board part and key tables under the schema's own names, every board holding the same parts. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "analyzeBoardParts" ("boardId" TEXT, "part" TEXT, "digest" TEXT, "content" TEXT, PRIMARY KEY ("boardId", "part"))');
  db.exec('CREATE TABLE "analyzeBoardKeys" ("boardId" TEXT, "key" TEXT, PRIMARY KEY ("boardId", "key"))');
  for (const id of EVERY) for (const part of [...PARTS, EVIDENCE, VALUES]) db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(id, part, 'd', '{}');
  for (const [id, keys] of Object.entries(HELD)) for (const key of keys) db.prepare('INSERT INTO "analyzeBoardKeys" VALUES (?, ?)').run(id, key);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The parts of *boardId* a viewer holding *keys* is given under its key row, in name order; no keys is a client's own evaluation. */
async function parts(delegate: QueryDelegate, boardId: string, keys?: string[]): Promise<string[]> {
  const held = await delegate.run(mustGetQuery(queries, 'analyzeBoards.parts').fn({args: {boardId} as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any);
  return ((held as unknown as {parts: {part: string}[]} | undefined)?.parts ?? []).map(/** The part's name. */ row => row.part).sort();
}

/** The boards out of every one whose parts a viewer holding *keys* is given. */
async function opened(delegate: QueryDelegate, keys?: string[]): Promise<string[]> {
  const given: string[] = [];
  for (const boardId of EVERY) if ((await parts(delegate, boardId, keys)).length) given.push(boardId);
  return given;
}

/** The stored keys are the whole grant: a board's parts are given when the board holds one of the viewer's keys. */
test('a board\'s parts are given for a board holding one of the viewer\'s keys and for no other', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate, VIEWER), [OPEN, OWN]);
  assert.deepEqual(await opened(delegate, ['audience:public']), []);
  assert.deepEqual(await parts(delegate, OWN, VIEWER), PARTS);
});

/** An operator holds the evidence key and no account's own key, so a custom benchmark's board stays its owner's. */
test('an operator is given the boards carrying the operator key and no account\'s own board', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate, ['audience:public', 'audience:signed_in', 'audience:evidence', 'user:operator']), [OPEN, OPERATORS]);
});

/** A key the database removes closes the board at the next evaluation, and a key it adds opens one. */
test('a board\'s parts follow its key rows as they change', async () => {
  const {db, delegate} = replica();
  db.prepare('DELETE FROM "analyzeBoardKeys" WHERE "boardId" = ? AND "key" = ?').run(OPEN, 'audience:signed_in');
  db.prepare('INSERT INTO "analyzeBoardKeys" VALUES (?, ?)').run(CLOSED, 'user:viewer');
  db.prepare('INSERT INTO "analyzeBoardKeys" VALUES (?, ?)').run(UNKEYED, 'audience:signed_in');
  assert.deepEqual(await opened(delegate, VIEWER), [OWN, CLOSED, UNKEYED]);
});

/** A held key opens the board's document, never the evidence rows stored beside it. */
test('a held key gives no evidence part', async () => {
  const {delegate} = replica();
  assert.equal((await parts(delegate, OPEN, VIEWER)).includes(EVIDENCE), false);
});

/** An open tab from before the values were stored is given exactly the parts it was given then. */
test('a held key gives no values part, and still every task field part', async () => {
  const {db, delegate} = replica();
  db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(OPEN, '["task_field", "a/t1"]', 'd', '{}');
  assert.deepEqual(await parts(delegate, OPEN, VIEWER), [...PARTS, '["task_field", "a/t1"]'].sort());
});

/** A viewer holding two of a board's keys is given one key row, so no part comes twice. */
test('a viewer holding two of a board\'s keys is given each part once', async () => {
  const {delegate} = replica();
  assert.deepEqual(await parts(delegate, OPEN, ['audience:evidence', 'audience:signed_in']), PARTS);
});

/** Dropping the key row a live read stands on moves it to the viewer's other key in the same commit, never to an empty answer. */
test('a live read keeps every part when the board drops the held key it was reading under', () => {
  const {delegate} = replica();
  const view = delegate.materialize(mustGetQuery(queries, 'analyzeBoards.parts').fn({args: {boardId: OPEN} as any, ctx: {userId: 'viewer', keys: HELD[OPEN]} as any}) as any) as any;
  const shown: {key?: string; parts: string[]}[] = [];
  view.addListener(/** Record each answer the view publishes. */ (held: any) => shown.push({key: held?.key, parts: (held?.parts ?? []).map((row: {part: string}) => row.part).sort()}));
  const first = shown[0].key;
  delegate.batchViewUpdates(/** Drop that key row in one transaction, as a refresh's commit does. */ () => {
    // Zero's source change is [type, row, extra], and 1 is a remove.
    for (const _ of delegate.getSource('analyzeBoardKeys').push([1, {boardId: OPEN, key: first!}, null] as any)) { /* run the push */ }
  });
  assert.deepEqual(shown.map(answer => answer.parts), [PARTS, PARTS]);
  assert.ok(first && shown[1].key && shown[1].key !== first);
  view.destroy();
});

/** The client holds no keys, so it keeps the parts under whichever key row the server synced; parts arrive only under one. */
test('a client evaluating a board without keys keeps every part under a synced key row', async () => {
  const {delegate} = replica();
  assert.deepEqual(await opened(delegate), [OPEN, OWN, CLOSED, OPERATORS]);
});
