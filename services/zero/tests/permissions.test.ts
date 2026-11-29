import assert from 'node:assert/strict';
import test from 'node:test';
import postgres from 'postgres';
import {permissionsReader} from '../src/permissions.ts';

test('the reader returns the list the database stores for an account, and an empty one for an inactive or unknown account', /** Write an account
 *  through the migrated schema, whose own triggers store its list, then read it as the query server does. */ async t => {
  const url = process.env.ZERO_TEST_DATABASE_URL;
  if (!url) {t.skip('ZERO_TEST_DATABASE_URL must name an owned ge_test database'); return;}
  assert.match(new URL(url).pathname, /^\/ge_test/);
  const sql = postgres(url, {max: 1, onnotice: /** Ignore fixture database notices. */ () => {}});
  const account = `zero-permissions-${process.pid}-${Math.random().toString(16).slice(2)}`;
  t.after(/** Remove only the account this test wrote. */ async () => {
    await sql`DELETE FROM public.users WHERE user_id = ${account}`;
    await sql.end({timeout: 1});
  });
  const held = permissionsReader(sql);
  assert.deepEqual(await held(account), []);
  await sql`INSERT INTO public.users (user_id, role) VALUES (${account}, 'contributor')`;
  const [stored] = await sql<{keys: string[]}[]>`SELECT public.user_permission_keys(${account}) AS keys`;
  assert.ok(stored.keys.includes(`user:${account}`), 'the schema stores no key for the account itself');
  assert.deepEqual([...await held(account)].sort(), [...stored.keys].sort());
  await sql`UPDATE public.users SET is_active = false WHERE user_id = ${account}`;
  assert.deepEqual(await held(account), []);
});
