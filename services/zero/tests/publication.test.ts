import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {publicationDocument, publicationTables} from '../src/publication.ts';

const committed = JSON.parse(readFileSync(new URL('../publication.json', import.meta.url), 'utf8'));

test('publication.json lists every table the client schema names (run `npm run publication`)', () => {
  assert.deepEqual(committed, publicationDocument());
});

test('upstream names win over client keys, and columns sort', () => {
  // Shaped like schema.ts columns: each carries its type, some an upstream serverName.
  const tables = {scrubOwners: {serverName: 'users', columns: {userId: {type: 'string', serverName: 'user_id'}, id: {type: 'string'}}},
    tasks: {columns: {taskId: {type: 'string', serverName: 'task_id'}}}};
  assert.deepEqual(publicationTables(tables), [
    {table: 'tasks', columns: ['task_id']}, {table: 'users', columns: ['id', 'user_id']}]);
});

test('the login that is granted the columns is named once, beside the list', () => {
  assert.match(committed.zero_server_db_login, /^ge-dev-zero@.+\.iam$/);
});

test('campaign cells publish their frozen role alongside raw reward', () => {
  const tasks = publicationDocument().tables.find(row => row.table === 'campaign_tasks');
  assert.ok(tasks);
  assert.ok(tasks.columns.includes('machine_result_role'));
  assert.ok(tasks.columns.includes('reward'));
  assert.ok(!tasks.columns.includes('group_id'));
});
