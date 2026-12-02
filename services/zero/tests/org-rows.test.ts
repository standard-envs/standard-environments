import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {GITHUB_MEMBERSHIP_MS, queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the proxy stands in for. */ function () {}, {
  get: /** `withContext` gives this context again; every other log method drops its line. */ (_target, name) =>
    (name === 'withContext' ? /** This same context. */ () => silent : /** Drop the line. */ () => undefined),
  apply: /** A direct call logs nothing. */ () => undefined,
});

/** The orgs, their named members, the published accounts and the GitHub grants. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "scrubOwners" ("userId" TEXT PRIMARY KEY, "displayName" TEXT, "role" TEXT, "displayScrubGeneration" REAL, "permissionsGeneration" REAL)');
  db.exec('CREATE TABLE "orgs" ("name" TEXT PRIMARY KEY, "displayName" TEXT, "githubLogin" TEXT, "githubInstallationId" REAL)');
  db.exec('CREATE TABLE "orgMembers" ("org" TEXT, "userId" TEXT, "role" TEXT, PRIMARY KEY ("org", "userId"))');
  db.exec('CREATE TABLE "githubInstallationGrants" ("userId" TEXT, "installationId" REAL, "accountLogin" TEXT, "accountType" TEXT, "verifiedAt" REAL, PRIMARY KEY ("userId", "installationId"))');
  db.exec(`INSERT INTO "scrubOwners" VALUES ('alice', 'Alice', 'contributor', 1, 1), ('bob', 'Bob', 'contributor', 1, 1), ('carol', 'Carol', 'contributor', 1, 1), ('dave', NULL, 'contributor', 1, 1), ('eve', 'Eve', 'contributor', 1, 1), ('erin', 'Erin', 'lab', 1, 1)`);
  db.exec(`INSERT INTO "orgs" VALUES ('acme', 'Acme', 'acme-inc', 7), ('beta', 'Beta', NULL, 8), ('gamma', 'Gamma', NULL, 9), ('delta', 'Delta', NULL, 10)`);
  db.exec(`INSERT INTO "orgMembers" VALUES ('acme', 'alice', 'owner'), ('acme', 'bob', 'member'), ('beta', 'bob', 'owner'), ('delta', 'erin', 'owner')`);
  const fresh = Date.now();
  const stale = fresh - 31 * 24 * 60 * 60 * 1000;
  db.exec(`INSERT INTO "githubInstallationGrants" VALUES
    ('alice', 9, 'gamma-inc', 'Organization', ${fresh}),
    ('carol', 7, 'acme-inc', 'Organization', ${fresh}),
    ('bob', 8, 'beta-inc', 'Organization', ${fresh}),
    ('eve', 9, 'gamma-inc', 'User', ${fresh}),
    ('dave', 7, 'acme-inc', 'Organization', ${stale})`);
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** The answer to one org query for the viewer *userId* in *role*. */
async function answer(delegate: QueryDelegate, name: string, userId: string, role = 'contributor'): Promise<any> {
  return delegate.run(mustGetQuery(queries, name).fn({args: {} as any, ctx: {userId, role} as any}) as any);
}

/** One org's member names, owners first as REST orders them. */
const names = (org: any): string[] => org.members.map(/** The member's name. */ (member: any) => member.user.displayName ?? member.userId);

test('a viewer reads only the orgs they belong to, with only those orgs’ members and fresh grants', /** Query the in-memory replica as each viewer. */ async () => {
  const {delegate} = replica();
  const alice = await answer(delegate, 'organizations.named', 'alice');
  assert.deepEqual(alice.map(/** The org name. */ (org: any) => org.name), ['acme']);
  assert.deepEqual(names(alice[0]), ['Alice', 'Bob']);
  assert.deepEqual(alice[0].githubGrants.map(/** A fresh GitHub member. */ (grant: any) => grant.user.displayName), ['Carol']);
  assert.equal(JSON.stringify(alice).includes('beta'), false);

  const bob = await answer(delegate, 'organizations.named', 'bob');
  assert.deepEqual(bob.map(/** The org name. */ (org: any) => org.name), ['acme', 'beta']);
  assert.deepEqual(bob[1].members.map(/** The owner. */ (member: any) => [member.user.displayName, member.role]), [['Bob', 'owner']]);
});

test('a GitHub-only member reads the org their fresh grant names, and no stale grant counts', /** Query the GitHub-only path for a fresh and a stale grant. */ async () => {
  const {delegate} = replica();
  const alice = await answer(delegate, 'organizations.github', 'alice');
  assert.deepEqual(alice.map(/** The org name. */ (org: any) => org.name), ['gamma']);
  assert.deepEqual(alice[0].githubGrants.map(/** The grant holder. */ (grant: any) => grant.user.displayName), ['Alice']);
  // A User-account grant on the same installation is not an org membership.
  assert.deepEqual(await answer(delegate, 'organizations.github', 'eve'), []);
  assert.deepEqual(await answer(delegate, 'githubOrganizations.own', 'eve'), []);

  const dave = await answer(delegate, 'organizations.github', 'dave');
  assert.deepEqual(dave, []);
  assert.deepEqual(await answer(delegate, 'organizations.named', 'dave'), []);
});

test('the suggestion list is the viewer’s own fresh Organization grants only', /** Query the suggestions for each viewer. */ async () => {
  const {delegate} = replica();
  assert.deepEqual((await answer(delegate, 'githubOrganizations.own', 'alice')).map(/** The login. */ (grant: any) => grant.accountLogin), ['gamma-inc']);
  assert.deepEqual((await answer(delegate, 'githubOrganizations.own', 'bob')).map(/** The login. */ (grant: any) => grant.accountLogin), ['beta-inc']);
  assert.deepEqual(await answer(delegate, 'githubOrganizations.own', 'dave'), []);
});

test('a lab viewer reads no orgs, as the REST route refuses them', /** Query each org read under a lab role. */ async () => {
  const {delegate} = replica();
  assert.deepEqual(await answer(delegate, 'organizations.named', 'erin', 'lab'), []);
  assert.deepEqual(await answer(delegate, 'organizations.github', 'erin', 'lab'), []);
  assert.deepEqual(await answer(delegate, 'githubOrganizations.own', 'erin', 'lab'), []);
  const member = await answer(delegate, 'organizations.named', 'erin', 'contributor');
  assert.deepEqual(member.map(/** The org name. */ (org: any) => org.name), ['delta']);
});

test('the org queries use the API’s 30-day GitHub membership lifetime', /** One policy, checked across the two languages. */ () => {
  const source = readFileSync(new URL('../../api/src/ge_api/services/orgs.py', import.meta.url), 'utf8');
  const match = /GITHUB_MEMBERSHIP_LIFETIME = timedelta\(days=(\d+)\)/.exec(source);
  assert.ok(match, 'the API must state its GitHub membership lifetime');
  assert.equal(Number(match[1]) * 24 * 60 * 60 * 1000, GITHUB_MEMBERSHIP_MS);
});

test('the browser’s local evaluation, which carries no role, keeps the membership query', /** A local view is not the authorization check. */ async () => {
  const {delegate} = replica();
  const rows = await delegate.run(mustGetQuery(queries, 'organizations.named').fn({args: {} as any, ctx: {userId: 'alice'} as any}) as any) as any[];
  assert.deepEqual(rows.map(/** The org name. */ (org: any) => org.name), ['acme']);
});

test('admin and dev roles read the orgs too', /** The allow path includes both operator roles. */ async () => {
  const {delegate} = replica();
  for (const role of ['admin', 'dev']) {
    const rows = await answer(delegate, 'organizations.named', 'alice', role);
    assert.deepEqual(rows.map(/** The org name. */ (org: any) => org.name), ['acme'], role);
  }
});
