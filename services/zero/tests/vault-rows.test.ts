import assert from 'node:assert/strict';
import test from 'node:test';
import {mustGetQuery} from '@rocicorp/zero';
import {Database, QueryDelegate} from '@rocicorp/zero/zqlite';
import {queries} from '../src/queries.ts';
import {schema} from '../src/schema.ts';

/** A log context that drops SQLite query logs. */
const silent: any = new Proxy(/** The callable the context stands in for. */ function () {}, {
  get: /** Return this context or a silent log method. */ (_target, name) => name === 'withContext' ? /** Reuse this context. */ () => silent : /** Drop the method call. */ () => undefined,
  apply: /** Drop direct log calls. */ () => undefined,
});

/** An in-memory replica with two owners, one revoked row and equal-date rows. */
function replica(): {db: Database; delegate: QueryDelegate} {
  const db = new Database(silent, ':memory:');
  db.exec('CREATE TABLE "userCredentials" ("credentialId" TEXT PRIMARY KEY, "userId" TEXT, "provider" TEXT, "kind" TEXT, "label" TEXT, "hint" TEXT, "isDefault" INTEGER, "createdAt" REAL, "lastUsedAt" REAL, "expiresAt" REAL, "revokedAt" REAL, "displayHealth" TEXT, "displayUnusableReason" TEXT, "adminCredentialId" TEXT, "vaultStatedBalance" JSON, "vaultUsage" JSON)');
  db.exec('CREATE TABLE "credentialVaultOptions" ("id" TEXT PRIMARY KEY, "options" JSON, "displayFacts" JSON)');
  const add = /** Insert one safe credential row under its owner. */ (id: string, owner: string, createdAt: number, revokedAt: number | null) =>
    db.prepare('INSERT INTO "userCredentials" ("credentialId", "userId", "provider", "kind", "label", "hint", "isDefault", "createdAt", "revokedAt", "displayHealth", "vaultStatedBalance", "vaultUsage") VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)').run(
      id, owner, 'openai', 'api_key', id, 'hint', createdAt, revokedAt, 'valid',
      '{"amount":"9007199254740993.01","on":"2026-12-02"}', '{"status":"ok","detail":"saved check","windows":[]}');
  add('alice-old', 'alice', 1, null);
  add('alice-new-b', 'alice', 2, null);
  add('alice-new-a', 'alice', 2, null);
  add('alice-revoked', 'alice', 3, 3);
  add('bob-key', 'bob', 4, null);
  db.prepare('INSERT INTO "credentialVaultOptions" VALUES (?, ?, ?)').run('deployment', '[{"provider":"openai"}]', '{"openai:api_key":{"credential_source":"byo_api_key"}}');
  db.prepare('INSERT INTO "credentialVaultOptions" VALUES (?, ?, ?)').run('unrelated', '[]', '{}');
  return {db, delegate: new QueryDelegate(silent, db, schema)};
}

/** Evaluate the named Vault query as the authenticated viewer. */
async function answer(delegate: QueryDelegate, name: string, userId: string): Promise<any> {
  return delegate.run(mustGetQuery(queries, name).fn({args: {} as any, ctx: {userId} as any}) as any);
}

test('vault credentials include only the viewer’s live rows in stable newest-first order', /** Exercise owner and revoked filters on actual returned rows. */ async () => {
  const {db, delegate} = replica();
  try {
    const alice = await answer(delegate, 'vault.credentials', 'alice');
    assert.deepEqual(alice.map(/** The returned credential id. */ (row: any) => row.credentialId), ['alice-new-a', 'alice-new-b', 'alice-old']);
    assert.deepEqual((await answer(delegate, 'vault.credentials', 'bob')).map(/** The returned credential id. */ (row: any) => row.credentialId), ['bob-key']);
    assert.deepEqual(await answer(delegate, 'vault.credentials', 'stranger'), []);
    assert.deepEqual(alice[0].vaultStatedBalance, {amount: '9007199254740993.01', on: '2026-12-02'});
    assert.equal(alice[0].vaultUsage.detail, 'saved check');
    db.prepare('UPDATE "userCredentials" SET "revokedAt" = 5, "vaultUsage" = NULL WHERE "credentialId" = ?').run('alice-new-a');
    assert.deepEqual((await answer(delegate, 'vault.credentials', 'alice')).map(/** The returned credential id. */ (row: any) => row.credentialId), ['alice-new-b', 'alice-old']);
    db.prepare('UPDATE "userCredentials" SET "displayHealth" = ?, "displayUnusableReason" = ?, "vaultUsage" = NULL WHERE "credentialId" = ?').run('expired', 'expired at the saved deadline', 'alice-new-b');
    const changed = await answer(delegate, 'vault.credentials', 'alice');
    assert.equal(changed[0].displayHealth, 'expired');
    assert.equal(changed[0].displayUnusableReason, 'expired at the saved deadline');
    assert.equal(changed[0].vaultUsage, null);
  } finally {db.close();}
});

test('vault options select the deployment row for either authenticated owner', /** Preserve JSON settings and ignore unrelated rows. */ async () => {
  const {db, delegate} = replica();
  try {
    for (const userId of ['alice', 'bob']) {
      const row = await answer(delegate, 'vault.options', userId);
      assert.equal(row.id, 'deployment');
      assert.deepEqual(row.options, [{provider: 'openai'}]);
      assert.equal(row.displayFacts['openai:api_key'].credential_source, 'byo_api_key');
    }
  } finally {db.close();}
});
