import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';
import {ACCOUNT, KEYS, SECRET, handleRequest, signedToken} from './access.ts';

const INTERNAL = '00000000-0000-4000-8000-000000000001';
const ACME = '00000000-0000-4000-8000-00000000000a';
const ANNS = '00000000-0000-4000-8000-0000000000a1';
const BOBS = '00000000-0000-4000-8000-0000000000b1';
const UNKNOWN = '00000000-0000-4000-8000-000000000999';
const MONTH = '2026-12';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});

// Review finding (a test database) shown invalid: this is Zero's in-memory ZQL evaluator, as in
// `owner-rows.test.ts`, not the PostgreSQL fixture Tests rule 5 bans; a mock would not run the rule.
/** Acme is ann's, with bob a member and cat removed from it; dora has an owner row in the internal one. */
function replica(): QueryDelegate {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "billingOrganizations" ("organizationId" TEXT PRIMARY KEY, "name" TEXT, "kind" TEXT, "createdAt" REAL)');
  db.exec('CREATE TABLE "billingOrganizationMembers" ("organizationId" TEXT, "userId" TEXT, "role" TEXT, "createdAt" REAL, PRIMARY KEY ("organizationId", "userId"))');
  db.exec('CREATE TABLE "organizationBilling" ("organizationId" TEXT PRIMARY KEY, "plan" TEXT, "balanceCents" REAL)');
  db.exec('CREATE TABLE "computeChargeTotals" ("month" TEXT, "organizationId" TEXT, "userId" TEXT, "feature" TEXT, "chargeCents" REAL, "runs" REAL, "running" REAL, PRIMARY KEY ("month", "organizationId", "userId", "feature"))');
  db.exec('CREATE TABLE "computeCharges" ("month" TEXT, "organizationId" TEXT, "userId" TEXT, "feature" TEXT, "subjectKind" TEXT, "subjectId" TEXT, "launchedAt" REAL, "chargeCents" REAL, "state" TEXT, PRIMARY KEY ("month", "organizationId", "userId", "feature", "subjectKind", "subjectId"))');
  db.exec(`INSERT INTO "billingOrganizations" VALUES ('${INTERNAL}', 'Standard Environments', 'internal', 1), ('${ANNS}', 'Personal', 'personal', 2), ('${ACME}', 'Acme', 'shared', 3), ('${BOBS}', 'Personal', 'personal', 4)`);
  db.exec(`INSERT INTO "billingOrganizationMembers" VALUES ('${ACME}', 'ann', 'owner', 3), ('${ACME}', 'bob', 'member', 4), ('${ANNS}', 'ann', 'owner', 2), ('${BOBS}', 'bob', 'owner', 4), ('${INTERNAL}', 'dora', 'owner', 1)`);
  db.exec(`INSERT INTO "organizationBilling" VALUES ('${INTERNAL}', 'prepaid', 10000), ('${ANNS}', 'prepaid', -250), ('${ACME}', 'prepaid', 5000), ('${BOBS}', 'prepaid', 0)`);
  for (const [organization, user, subject, at] of [[ACME, 'ann', 'r1', 1], [ACME, 'bob', 'r2', 2], [ACME, 'cat', 'r3', 3], [ANNS, 'ann', 'r4', 4], [INTERNAL, 'root', 'r5', 5]]) {
    db.exec(`INSERT INTO "computeChargeTotals" VALUES ('${MONTH}', '${organization}', '${user}', 'harbor_run', 12, 1, 0)`);
    db.exec(`INSERT INTO "computeCharges" VALUES ('${MONTH}', '${organization}', '${user}', 'harbor_run', 'job', '${subject}', ${at}, 12, 'charged')`);
  }
  db.exec(`INSERT INTO "computeCharges" VALUES ('${MONTH}', '${ACME}', 'bob', 'task_qa', 'task_qa_session', 'r6', 6, 3, 'charged'), ('2026-11', '${ACME}', 'bob', 'harbor_run', 'job', 'r0', 0, 3, 'charged')`);
  return new QueryDelegate(silent, db, schema);
}

/** One charges query's rows for the account *userId* names, on the server or in a browser. */
async function rows(name: string, userId: string, args: object = {}, browser = false): Promise<any[]> {
  return await query(name, userId, args, browser) as any[];
}
/** One charges query's answer (list or single row) for *userId*, on the server or in a browser. */
async function query(name: string, userId: string, args: object = {}, browser = false): Promise<any> {
  // The admin key opens our own books, so every viewer here holds it: charges must not read it.
  const ctx: SyncContext = browser ? {userId} : {userId, role: 'admin', keys: [`user:${userId}`, 'audience:owner']};
  return await replica().run(mustGetQuery(queries, `charges.${name}`).fn({args: args as any, ctx}) as any);
}
/** Who each total is for. */
const people = (totals: any[]): string[] => totals.map(/** The account charged. */ row => row.userId);
/** The runs listed, in their order. */
const runs = (found: any[]): string[] => found.map(/** The run's id. */ row => row.subjectId);

test('an account reads its own charges in every organization, and nobody else’s', /** Cat was removed from Acme and keeps what cat was charged there. */ async () => {
  assert.deepEqual((await rows('mine', 'ann')).map(/** Where each was charged. */ row => [row.userId, row.organizationId]), [['ann', ACME], ['ann', ANNS]]);
  assert.deepEqual(people(await rows('mine', 'cat')), ['cat']);
  assert.deepEqual(await rows('mine', 'zed'), []);
});

test('only a current owner reads a shared organization’s charges', /** The same answer on the server and in the browser, which holds only rows it was sent. */ async () => {
  for (const browser of [false, true]) {
    assert.deepEqual(people(await rows('organization', 'ann', {organizationId: ACME}, browser)), ['ann', 'bob', 'cat']);
    for (const [who, organizationId] of [['bob', ACME], ['cat', ACME], ['zed', ACME], ['dora', INTERNAL], ['root', INTERNAL], ['root', ACME], ['ann', ANNS]]) {
      assert.deepEqual(await rows('organization', who, {organizationId}, browser), [], `${who} ${organizationId}`);
      assert.deepEqual(await rows('runs', who, {organizationId, month: MONTH, limit: 9}, browser), [], `${who} ${organizationId} runs`);
    }
  }
});

test('runs list newest first, an account’s own or an organization’s for its owner', /** Narrowed by person and kind of work, within the page asked for. */ async () => {
  assert.deepEqual(runs(await rows('runs', 'bob', {month: MONTH, limit: 9})), ['r6', 'r2']);
  assert.deepEqual(runs(await rows('runs', 'bob', {month: MONTH, userId: 'ann', limit: 9})), []);
  assert.deepEqual(runs(await rows('runs', 'ann', {month: MONTH, organizationId: ACME, limit: 9})), ['r6', 'r3', 'r2', 'r1']);
  assert.deepEqual(runs(await rows('runs', 'ann', {month: MONTH, organizationId: ACME, limit: 2})), ['r6', 'r3']);
  assert.deepEqual(runs(await rows('runs', 'ann', {month: MONTH, organizationId: ACME, userId: 'bob', feature: 'harbor_run', limit: 9})), ['r2']);
});

test('the charge tables publish nothing our cost or markup could be read from', /** The whole list, so a column added later fails here. */ () => {
  const {tables} = JSON.parse(readFileSync(new URL('../publication.json', import.meta.url), 'utf8'));
  const published = Object.fromEntries(tables.map(/** One table's columns. */ ({table, columns}: {table: string; columns: string[]}) => [table, columns]));
  assert.deepEqual(published.compute_charge_totals, ['charge_cents', 'feature', 'month', 'organization_id', 'running', 'runs', 'user_id']);
  assert.deepEqual(published.compute_charges, ['charge_cents', 'feature', 'launched_at', 'month', 'organization_id', 'state', 'subject_id', 'subject_kind', 'user_id']);
  assert.deepEqual(published.organization_billing, ['balance_cents', 'organization_id', 'plan']);
  assert.deepEqual(published.organizations, ['created_at', 'kind', 'name', 'organization_id']);
  for (const privateTable of ['stripe_checkout_sessions', 'stripe_ledger_events', 'ledger_entries', 'starter_grant']) {
    assert.equal(published[privateTable], undefined, `${privateTable} must stay unpublished`);
  }
});

test('only a current owner of a personal or shared organization reads its balance', /** Rejects plain members, outsiders, admins without ownership, and the internal organization. */ async () => {
  for (const browser of [false, true]) {
    assert.deepEqual(JSON.parse(JSON.stringify(await query('balance', 'ann', {organizationId: ANNS}, browser))), {
      organizationId: ANNS, plan: 'prepaid', balanceCents: -250,
    });
    assert.deepEqual(JSON.parse(JSON.stringify(await query('balance', 'ann', {organizationId: ANNS.toUpperCase()}, browser))), {
      organizationId: ANNS, plan: 'prepaid', balanceCents: -250,
    });
    assert.deepEqual(JSON.parse(JSON.stringify(await query('balance', 'bob', {organizationId: BOBS}, browser))), {
      organizationId: BOBS, plan: 'prepaid', balanceCents: 0,
    });
    assert.deepEqual(JSON.parse(JSON.stringify(await query('balance', 'ann', {organizationId: ACME}, browser))), {
      organizationId: ACME, plan: 'prepaid', balanceCents: 5000,
    });
    for (const [who, organizationId] of [
      ['bob', ACME], ['cat', ACME], ['zed', ACME], ['root', ACME],
      ['bob', ANNS], ['ann', BOBS], ['root', ANNS],
      ['dora', INTERNAL], ['root', INTERNAL], ['ann', UNKNOWN],
    ]) {
      assert.equal(await query('balance', who, {organizationId}, browser), undefined, `${who} ${organizationId}`);
    }
  }
});

test('the server transforms charges.balance strictly for the token account and rejects malformed arguments', /** Verify server-side AST scoping and strict schema validation. */ async () => {
  const account = {secret: SECRET, held: /** The stored viewer permissions. */ async () => ({keys: KEYS, role: 'admin'})};
  const ask = /** One `charges.balance` transform request. */ (args: object) => handleRequest(new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: `Bearer ${signedToken()}`},
    body: JSON.stringify(['transform', [{id: '1', name: 'charges.balance', args: [args]}]])}), account);
  assert.equal((await ask({organizationId: 'not-a-uuid'})).status, 400);
  assert.equal((await ask({organizationId: ACME, userId: 'ann'})).status, 400);
  const response = await ask({organizationId: ACME.toUpperCase()});
  assert.equal(response.status, 200);
  const {queries: [{ast}]} = await response.json() as any;
  assert.equal(ast.table, 'organization_billing');
  assert.equal(ast.limit, 1);
  const serialized = JSON.stringify(ast.where);
  assert.ok(serialized.includes(ACME), 'normalizes organizationId to lowercase');
  assert.ok(serialized.includes('"personal"') && serialized.includes('"shared"'), 'scopes to personal and shared kinds');
  assert.ok(serialized.includes(`"${ACCOUNT}"`) && serialized.includes('"owner"'), 'binds token account with owner role');
});
