import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema, type SyncContext} from '../src/schema.ts';
import {KEYS, SECRET, handleRequest, signedToken} from './access.ts';

const INTERNAL = '00000000-0000-4000-8000-000000000001';
const ACME = '00000000-0000-4000-8000-00000000000a';
const BETA = '00000000-0000-4000-8000-00000000000b';
const ANNS = '00000000-0000-4000-8000-0000000000a1';
const TO_ZED = '00000000-0000-4000-8000-0000000000e1';
const TO_ANN = '00000000-0000-4000-8000-0000000000e2';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});

/** Acme (ann owns it, bob is in it), Beta (cat's), ann's own, and the internal one, where demoted dora still has a row. */
function replica(): QueryDelegate {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "scrubOwners" ("userId" TEXT PRIMARY KEY, "displayName" TEXT, "role" TEXT, "displayScrubGeneration" REAL, "permissionsGeneration" REAL)');
  db.exec('CREATE TABLE "billingOrganizations" ("organizationId" TEXT PRIMARY KEY, "name" TEXT, "kind" TEXT, "createdAt" REAL)');
  db.exec('CREATE TABLE "billingOrganizationMembers" ("organizationId" TEXT, "userId" TEXT, "role" TEXT, "createdAt" REAL, PRIMARY KEY ("organizationId", "userId"))');
  db.exec('CREATE TABLE "billingOrganizationInvitations" ("invitationId" TEXT PRIMARY KEY, "organizationId" TEXT, "email" TEXT, "role" TEXT, "createdAt" REAL)');
  db.exec(`INSERT INTO "scrubOwners" VALUES ('ann', 'Ann', 'contributor', 1, 1), ('bob', 'Bob', 'contributor', 1, 1), ('cat', 'Cat', 'contributor', 1, 1), ('dora', 'Dora', 'contributor', 1, 1)`);
  db.exec(`INSERT INTO "billingOrganizations" VALUES ('${INTERNAL}', 'Standard Environments', 'internal', 1), ('${ANNS}', 'Personal', 'personal', 2), ('${ACME}', 'Acme', 'shared', 3), ('${BETA}', 'Beta', 'shared', 4)`);
  db.exec(`INSERT INTO "billingOrganizationMembers" VALUES ('${ACME}', 'bob', 'member', 4), ('${ACME}', 'ann', 'owner', 3), ('${BETA}', 'cat', 'owner', 4), ('${ANNS}', 'ann', 'owner', 2), ('${INTERNAL}', 'dora', 'owner', 1)`);
  db.exec(`INSERT INTO "billingOrganizationInvitations" VALUES ('${TO_ZED}', '${ACME}', 'zed@example.com', 'member', 5), ('${TO_ANN}', '${BETA}', 'ann@example.com', 'owner', 6)`);
  return new QueryDelegate(silent, db, schema);
}

/** One query's answer for the viewer *ctx* names. */
async function answer(name: string, ctx: SyncContext, args: object = {}): Promise<any> {
  return replica().run(mustGetQuery(queries, `billingOrganizations.${name}`).fn({args: args as any, ctx}) as any);
}
/** A viewer as the server knows one. */
const viewer = (userId: string, role = 'contributor'): SyncContext => ({userId, role, keys: [`user:${userId}`], email: `${userId}@example.com`});
/** The organizations an answer lists, in its order. */
const ids = (rows: any[]): string[] => rows.map(/** The organization's id. */ row => row.organizationId);

test('a plain member reads who is in their organization by name, and who is invited by email', /** The whole answer, so a column or row too many fails. */ async () => {
  // Through JSON, which drops the reference count Zero keeps on each row.
  assert.deepEqual(JSON.parse(JSON.stringify(await answer('detail', viewer('bob'), {organizationId: ACME}))), {
    organizationId: ACME, name: 'Acme', kind: 'shared', createdAt: 3,
    members: [
      {organizationId: ACME, userId: 'ann', role: 'owner', createdAt: 3, user: {userId: 'ann', displayName: 'Ann', role: 'contributor', displayScrubGeneration: 1, permissionsGeneration: 1}},
      {organizationId: ACME, userId: 'bob', role: 'member', createdAt: 4, user: {userId: 'bob', displayName: 'Bob', role: 'contributor', displayScrubGeneration: 1, permissionsGeneration: 1}},
    ],
    invitations: [{invitationId: TO_ZED, organizationId: ACME, email: 'zed@example.com', role: 'member', createdAt: 5}],
  });
});

test('nobody opens an organization they are not in, and nobody opens the internal one', /** An outsider, an invited account, a demoted dev and the platform owner. */ async () => {
  for (const [who, organizationId] of [
    [viewer('cat'), ACME], [viewer('zed'), ACME], [viewer('root', 'admin'), ACME],
    [viewer('dora'), INTERNAL], [viewer('dora', 'dev'), INTERNAL], [viewer('root', 'admin'), INTERNAL],
  ] as const) {
    assert.equal(await answer('detail', who, {organizationId}), undefined, `${who.userId} ${who.role} ${organizationId}`);
  }
});

test('a viewer may use the organizations they are in, and the internal one by role alone', /** A leftover internal row grants nothing, and a dev needs none. */ async () => {
  for (const [who, usable] of [
    [viewer('ann'), [ANNS, ACME]], [viewer('bob'), [ACME]], [viewer('zed'), []],
    [viewer('dora'), []], [viewer('dora', 'lab'), []], [viewer('nell', 'dev'), [INTERNAL]], [viewer('ann', 'admin'), [INTERNAL, ANNS, ACME]],
  ] as const) {
    assert.deepEqual(ids(await answer('usable', who)), usable, `${who.userId} ${who.role}`);
  }
  // Only the viewer's own role comes with each, so a list shows no other member.
  const roles = (await answer('usable', viewer('bob'))).map(/** The member rows sent. */ (row: any) => row.members.map(/** Who, and as what. */ (member: any) => [member.userId, member.role]));
  assert.deepEqual(roles, [[['bob', 'member']]]);
});

test('the browser, which has no role, keeps the internal organization the server sent', /** Only a viewer whose role opened it holds that row. */ async () => {
  assert.deepEqual(ids(await answer('usable', {userId: 'ann'})), [INTERNAL, ANNS, ACME]);
});

test('an account reads the invitations sent to its own email, on the server and in the browser', /** Ann's own organization invited zed, which is not an invitation to ann. */ async () => {
  for (const ctx of [viewer('ann'), {userId: 'ann', email: 'ann@example.com'}]) {
    const [invitation, ...rest] = await answer('received', ctx);
    assert.deepEqual([invitation.invitationId, invitation.organization.name, rest], [TO_ANN, 'Beta', []]);
  }
  for (const ctx of [viewer('bob'), {userId: 'ann', email: null}, {userId: 'ann'}]) {
    assert.deepEqual(await answer('received', ctx), []);
  }
});

test('the server matches invitations to the email stored for the token’s account, whatever the request says', /** The transformed query carries that email. */ async () => {
  const account = {secret: SECRET, held: /** The stored row. */ async () => ({keys: KEYS, role: 'contributor', email: 'ann@example.com'})};
  const ask = /** One `received` request. */ (args: object) => handleRequest(new Request('http://localhost/query', {method: 'POST',
    headers: {Authorization: `Bearer ${signedToken()}`},
    body: JSON.stringify(['transform', [{id: '1', name: 'billingOrganizations.received', args: [args]}]])}), account);
  assert.equal((await ask({email: 'zed@example.com'})).status, 400);
  const {queries: [{ast}]} = await (await ask({})).json() as any;
  assert.deepEqual([ast.table, ast.where.left.name, ast.where.op, ast.where.right.value], ['organization_invitations', 'email', '=', 'ann@example.com']);
});
