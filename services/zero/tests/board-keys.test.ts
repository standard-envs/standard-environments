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

/** The parts a page opens from, one of each kind it loads later, a cell, and one of a section no list in the queries names. */
const FIRST = ['["board"]', '["stale"]', '["tasks"]'];
const SOMEDAY = '["a section stored one day", "k"]';
const LATER = [SOMEDAY, '["task_field", "a/t1"]', '["tool_names", "c1"]', VALUES];
const CELL = '["cells", "c1", "a/t1"]';
const STORED = [...FIRST, ...LATER, CELL, EVIDENCE];
/** A published benchmark's grant, whose judge pairing is another stored board, and the two ways a page names it. */
const BENCHMARK = 'abcdef00-0000-4000-8000-000000000041';
const GROUP = 'abcdef00-0000-4000-8000-000000000042';
const JUDGE = CLOSED;
const SELECTION = {benchmarkId: BENCHMARK, groupId: GROUP, partitionId: null};

/** `replica` with every kind of part on each board, and OPEN's grant to every signed-in account. */
function sharedReplica(): {db: Database; delegate: QueryDelegate} {
  const {db, delegate} = replica();
  db.exec('DELETE FROM "analyzeBoardParts"');
  for (const id of EVERY) for (const part of STORED) db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(id, part, 'd', '{}');
  db.exec('CREATE TABLE "publicAnalyzeBoards" ("boardId" TEXT PRIMARY KEY, "key" TEXT, "benchmarkId" TEXT, "settingsId" TEXT, "groupId" TEXT, "partitionId" TEXT, "isDefault" INTEGER, "computedAt" REAL, "judgeBoardId" TEXT, "judgeComputedAt" REAL, "status" TEXT)');
  db.prepare('INSERT INTO "publicAnalyzeBoards" VALUES (?, ?, ?, NULL, ?, ?, 1, 1, ?, 1, ?)').run(OPEN, 'audience:signed_in', BENCHMARK, GROUP, 'p-1', JUDGE, '{}');
  return {db, delegate};
}

type Opened = {parts: {part: string}[]; judgeParts?: {part: string}[]} | undefined;
/** One of the board queries as *keys* ask it. */
const asked = (name: string, args: object, keys?: string[]) =>
  mustGetQuery(queries, `analyzeBoards.${name}` as 'analyzeBoards.parts').fn({args: args as any, ctx: {userId: 'viewer', ...(keys ? {keys} : {})} as any}) as any;
/** The part names in *rows*, in name order. */
const names = (rows: {part: string}[] = []) => rows.map(/** The part's name. */ row => row.part).sort();
/** The part names query *name* gives a viewer holding *keys*, or undefined when it opens nothing. */
async function given(delegate: QueryDelegate, name: string, args: object, keys?: string[]): Promise<string[] | undefined> {
  const row = await delegate.run(asked(name, args, keys)) as unknown as Opened;
  return row && names(row.parts);
}

/** The first view and the values open by the same key rows as the whole board, and by nothing else. */
test('a viewer without a key gets nothing from the first view or the values', async () => {
  const {delegate} = sharedReplica();
  const operator = ['audience:public', 'audience:signed_in', 'audience:evidence', 'user:operator'];
  for (const name of ['view', 'values']) {
    for (const [keys, open] of [[VIEWER, [OPEN, OWN]], [operator, [OPEN, OPERATORS]], [['audience:public'], []], [undefined, [OPEN, OWN, CLOSED, OPERATORS]]] as const) {
      const found: string[] = [];
      for (const boardId of EVERY) if (await given(delegate, name, {boardId}, keys && [...keys])) found.push(boardId);
      assert.deepEqual(found, open, `${name} for ${keys}`);
    }
  }
});

/** A grant opens to its key's holders alone: the judge board's own key, which the viewer lacks, neither helps nor hinders. */
test('a viewer without the grant\'s key gets nothing from the shared first view or values', async () => {
  const {delegate} = sharedReplica();
  for (const name of ['publicView', 'publicValues']) {
    assert.equal(await given(delegate, name, SELECTION, ['audience:public', 'user:stranger']), undefined, name);
    assert.ok(await given(delegate, name, SELECTION, VIEWER), name);
    assert.equal(await given(delegate, name, {...SELECTION, partitionId: 'p-2'}, VIEWER), undefined, name);
  }
});

/** The first view is three named parts, and what it leaves out arrives with the values, a section stored one day included. */
test('the first view carries no cell, and with the values it is the whole board less its cells', async () => {
  const {delegate} = sharedReplica();
  for (const [view, values, whole, args] of [['view', 'values', 'parts', {boardId: OPEN}], ['publicView', 'publicValues', 'publicSelection', SELECTION]] as const) {
    const first = await given(delegate, view, args, VIEWER), later = await given(delegate, values, args, VIEWER);
    assert.deepEqual(first, FIRST, view);
    assert.deepEqual(later, [...LATER].sort(), values);
    const today = await given(delegate, whole, args, VIEWER);
    assert.ok(today?.includes(SOMEDAY) && today.includes(CELL), whole);
    assert.deepEqual([...first!, ...later!].filter(/** The values parts repeat the cells. */ part => part !== VALUES).sort(), today!.filter(part => part !== CELL), whole);
  }
});

/** The judge pairing comes with the shared first view as it does with today's read, and the values leave it out. */
test('the shared first view carries the judge pairing as the whole read does', async () => {
  const {delegate} = sharedReplica();
  const [whole, first, later] = await Promise.all(['publicSelection', 'publicView', 'publicValues'].map(name => delegate.run(asked(name, SELECTION, VIEWER)))) as unknown as Opened[];
  assert.ok(whole?.judgeParts?.length);
  assert.deepEqual(names(first?.judgeParts), names(whole.judgeParts));
  assert.equal(later?.judgeParts, undefined);
});

/** A withdrawal deletes the grant row, and that commit takes both open reads with it. */
test('a withdrawn grant empties the open shared first view and values', () => {
  const {db, delegate} = sharedReplica();
  const row = {...db.prepare('SELECT * FROM "publicAnalyzeBoards"').get<Record<string, unknown>>(), isDefault: true, status: {}};
  const shown: Record<string, number[]> = {publicView: [], publicValues: []};
  const views = Object.entries(shown).map(/** Open one read and count the parts of each answer. */ ([name, counts]) => {
    const view = delegate.materialize(asked(name, SELECTION, VIEWER)) as any;
    view.addListener(/** Record how many parts it holds. */ (held: Opened) => counts.push(held ? held.parts.length : 0));
    return view;
  });
  delegate.batchViewUpdates(/** Delete the grant in one transaction, as a withdrawal's commit does. */ () => {
    for (const _ of delegate.getSource('publicAnalyzeBoards').push([1, row, null] as any)) { /* run the push */ }
  });
  assert.deepEqual(shown, {publicView: [FIRST.length, 0], publicValues: [LATER.length, 0]});
  for (const view of views) view.destroy();
});

const GRANT_SELECTION = {ownerKind: 'benchmark', ownerId: BENCHMARK, groupId: GROUP, partitionId: null};

/** `sharedReplica` extended with `analyzeBoardGrants` and `analyzeBoardStates` rows across priorities 1..4. */
function authorizedReplica(): {db: Database; delegate: QueryDelegate} {
  const {db, delegate} = sharedReplica();
  db.exec('CREATE TABLE "analyzeBoardGrants" ("boardId" TEXT, "key" TEXT, "priority" INTEGER, "ownerKind" TEXT, "ownerId" TEXT, "settingsId" TEXT, "groupId" TEXT, "partitionId" TEXT, "isDefault" INTEGER, "computedAt" REAL, "judgeBoardId" TEXT, "judgeComputedAt" REAL, "status" TEXT, PRIMARY KEY ("boardId", "key"))');
  db.exec('CREATE TABLE "analyzeBoardStates" ("boardId" TEXT, "key" TEXT, "priority" INTEGER, "ownerKind" TEXT, "ownerId" TEXT, "settingsId" TEXT, "groupId" TEXT, "partitionId" TEXT, "isDefault" INTEGER, "waiting" INTEGER, PRIMARY KEY ("boardId", "key"))');
  const insertGrant = db.prepare('INSERT INTO "analyzeBoardGrants" VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 1, 1, ?, 1, ?)');
  insertGrant.run(OPEN, 'user:owner', 1, 'benchmark', BENCHMARK, GROUP, 'p-1', JUDGE, '{"who":"owner"}');
  insertGrant.run(OPEN, 'audience:evidence', 2, 'benchmark', BENCHMARK, GROUP, 'p-1', JUDGE, '{"who":"admin"}');
  insertGrant.run(OPEN, `bench:${BENCHMARK}`, 3, 'benchmark', BENCHMARK, GROUP, 'p-1', JUDGE, '{"who":"sharee"}');
  insertGrant.run(OPEN, 'org_member:org-1', 4, 'benchmark', BENCHMARK, GROUP, 'p-1', JUDGE, '{"who":"member"}');
  return {db, delegate};
}

/** Priority ordering ensures admin-owners and multi-key viewers deterministically receive their highest-priority grant. */
test('authorized grants and states select deterministically by priority and enforce bench_owner exclusion', async () => {
  const {db, delegate} = authorizedReplica();
  const adminOwner = await delegate.run(asked('grantView', GRANT_SELECTION, ['audience:evidence', 'user:owner', 'org_member:org-1'])) as any;
  assert.equal(adminOwner?.key, 'user:owner');
  assert.deepEqual(names(adminOwner?.parts), FIRST);
  assert.ok(adminOwner?.judgeParts?.length);

  const nonOwnerAdmin = await delegate.run(asked('grantView', GRANT_SELECTION, ['audience:evidence', 'user:other-admin', 'org_member:org-1'])) as any;
  assert.equal(nonOwnerAdmin?.key, 'audience:evidence');

  const dualShareeMember = await delegate.run(asked('grantView', GRANT_SELECTION, ['user:sharee', `bench:${BENCHMARK}`, 'org_member:org-1'])) as any;
  assert.equal(dualShareeMember?.key, `bench:${BENCHMARK}`);

  const memberOnly = await delegate.run(asked('grantView', GRANT_SELECTION, ['user:member', 'org_member:org-1'])) as any;
  assert.equal(memberOnly?.key, 'org_member:org-1');

  // Remove priority-1 owner row: a non-admin owner holding `bench_owner:<id>` must NEVER fall through to sharee or org-member rows.
  db.prepare('DELETE FROM "analyzeBoardGrants" WHERE "key" = ?').run('user:owner');
  const ownerDenied = await delegate.run(asked('grantView', GRANT_SELECTION, ['user:owner', `bench_owner:${BENCHMARK}`, `bench:${BENCHMARK}`, 'org_member:org-1']));
  assert.equal(ownerDenied, undefined);

  // Empty keys (inactive account) receive nothing.
  assert.equal(await delegate.run(asked('grantView', GRANT_SELECTION, [])), undefined);

  // States follow identical priority order and bench_owner exclusion.
  const insertState = db.prepare('INSERT INTO "analyzeBoardStates" VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 1, ?)');
  insertState.run(OPEN, 'user:owner', 1, 'benchmark', BENCHMARK, GROUP, 'p-1', 1);
  insertState.run(OPEN, 'audience:evidence', 2, 'benchmark', BENCHMARK, GROUP, 'p-1', 0);
  insertState.run(OPEN, `bench:${BENCHMARK}`, 3, 'benchmark', BENCHMARK, GROUP, 'p-1', 1);
  const ownerState = await delegate.run(asked('grantState', GRANT_SELECTION, ['audience:evidence', 'user:owner'])) as any;
  assert.equal(ownerState?.key, 'user:owner');
  assert.equal(ownerState?.waiting, true);
  db.prepare('DELETE FROM "analyzeBoardStates" WHERE "key" = ?').run('user:owner');
  const ownerNoFallbackState = await delegate.run(asked('grantState', GRANT_SELECTION, ['user:owner', `bench_owner:${BENCHMARK}`, `bench:${BENCHMARK}`]));
  assert.equal(ownerNoFallbackState, undefined);
});

/** Authorized grant views carry first-view, later (including team parts), and whole parts, and empty on withdrawal. */
test('authorized grant views split parts like public views and empty open views on withdrawal', async () => {
  const {db, delegate} = authorizedReplica();
  db.prepare('INSERT INTO "analyzeBoardParts" VALUES (?, ?, ?, ?)').run(OPEN, '["team_seats"]', 'dt', '{}');
  const first = await given(delegate, 'grantView', GRANT_SELECTION, ['user:owner']);
  const later = await given(delegate, 'grantValues', GRANT_SELECTION, ['user:owner']);
  const whole = await given(delegate, 'grantSelection', GRANT_SELECTION, ['user:owner']);
  assert.deepEqual(first, FIRST);
  assert.ok(later?.includes('["team_seats"]'));
  assert.ok(whole?.includes('["team_seats"]'));

  const row = {...db.prepare('SELECT * FROM "analyzeBoardGrants" WHERE "key" = ?').get<Record<string, unknown>>('user:owner'), isDefault: true, status: {}};
  const shown: Record<string, number[]> = {grantView: [], grantValues: []};
  const views = Object.entries(shown).map(/** Open one authorized grant read and count its parts. */ ([name, counts]) => {
    const view = delegate.materialize(asked(name, GRANT_SELECTION, ['user:owner'])) as any;
    view.addListener(/** Record how many parts the view holds. */ (held: Opened) => counts.push(held ? held.parts.length : 0));
    return view;
  });
  delegate.batchViewUpdates(/** Withdraw the owner's grant row in one transaction. */ () => {
    for (const _ of delegate.getSource('analyzeBoardGrants').push([1, row, null] as any)) { /* run the push */ }
  });
  assert.deepEqual(shown, {grantView: [FIRST.length, 0], grantValues: [LATER.length + 1, 0]});
  for (const view of views) view.destroy();
});
