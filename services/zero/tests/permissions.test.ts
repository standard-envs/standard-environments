import assert from 'node:assert/strict';
import test from 'node:test';
import postgres from 'postgres';
import {permissionsReader, readerClient} from '../src/permissions.ts';

test('the server ends a read that outlasts the deadline, and the client reads on', /** Run a two-second read under a
 *  50 ms deadline; without the bound it would run to its end holding its connection. */ async t => {
  const url = process.env.ZERO_TEST_DATABASE_URL;
  if (!url) {t.skip('ZERO_TEST_DATABASE_URL must name an owned ge_test database'); return;}
  assert.match(new URL(url).pathname, /^\/ge_test/);
  const base = readerClient(url, 50);
  t.after(/** Close the bounded client. */ () => base.end({timeout: 1}));
  const [bound] = await base<{statement_timeout: string}[]>`SHOW statement_timeout`;
  assert.equal(bound.statement_timeout, '50ms');
  await assert.rejects(base`SELECT pg_sleep(2)`, {code: '57014'});
  assert.deepEqual(await permissionsReader(base)(`zero-permissions-none-${process.pid}`), {keys: [], role: ''});
});

test('the reader returns the list the database stores for an account, and an empty one for an inactive or unknown account', /** Write an account
 *  through the migrated schema, whose own triggers store its list, then read it as the query server does. */ async t => {
  const url = process.env.ZERO_TEST_DATABASE_URL;
  if (!url) {t.skip('ZERO_TEST_DATABASE_URL must name an owned ge_test database'); return;}
  assert.match(new URL(url).pathname, /^\/ge_test/);
  // A real database on purpose: the Zero gate still builds one (okf/runbooks/pre-push-reviews.md),
  // and no mock holds the list the schema's triggers store.
  const sql = postgres(url, {max: 1, onnotice: /** Ignore fixture database notices. */ () => {}});
  const account = `zero-permissions-${process.pid}-${Math.random().toString(16).slice(2)}`;
  t.after(/** Remove only the rows this account owns, its trigger-made organization before the user. */ async () => {
    try {
      await sql`DELETE FROM public.organization_members WHERE user_id = ${account}`;
      await sql`DELETE FROM public.organizations WHERE created_by = ${account}`;
      await sql`DELETE FROM public.users WHERE user_id = ${account}`;
    } finally {
      await sql.end({timeout: 1});
    }
  });
  const held = permissionsReader(sql);
  assert.deepEqual(await held(account), {keys: [], role: ''});
  await sql`INSERT INTO public.users (user_id, role) VALUES (${account}, 'contributor')`;
  const [stored] = await sql<{keys: string[]}[]>`SELECT public.user_permission_keys(${account}) AS keys`;
  assert.ok(stored.keys.includes(`user:${account}`), 'the schema stores no key for the account itself');
  const answer = await held(account);
  assert.deepEqual([...answer.keys].sort(), [...stored.keys].sort());
  assert.equal(answer.role, 'contributor');
  await sql`UPDATE public.users SET role = 'lab' WHERE user_id = ${account}`;
  assert.equal((await held(account)).role, 'lab');
  await sql`UPDATE public.users SET is_active = false WHERE user_id = ${account}`;
  assert.deepEqual((await held(account)).keys, []);
});
