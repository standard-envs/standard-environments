import assert from 'node:assert/strict';
import {once} from 'node:events';
import {mkdtemp, rm} from 'node:fs/promises';
import {createServer} from 'node:net';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {LogContext} from '@rocicorp/logger';
import postgres from 'postgres';
import {pgClient} from '../node_modules/@rocicorp/zero/out/zero-cache/src/types/pg.js';
import {cloudSqlEnvironment, cloudSqlIpType} from '../src/config.ts';

test('the pinned driver selects the connector Unix socket for every Zero database', async t => {
  const environment = cloudSqlEnvironment('/run/ge-zero', 'zero@example.iam', 'ge');
  const previous = new Map(Object.keys(environment).map(key => [key, process.env[key]]));
  Object.assign(process.env, environment);
  t.after(() => {
    for (const [key, value] of previous) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
  for (const name of ['ZERO_UPSTREAM_DB', 'ZERO_CVR_DB', 'ZERO_CHANGE_DB']) {
    const sql = postgres(environment[name]!);
    try {
      assert.equal(sql.options.path, '/run/ge-zero/.s.PGSQL.5432');
      assert.equal(sql.options.user, 'zero@example.iam');
      assert.equal(sql.options.database, 'ge');
      assert.equal(sql.options.ssl, false);
      assert.equal('host' in sql.options.connection, false);
    } finally {
      await sql.end();
    }
  }
});

test('the actual Zero socket factory reaches the private connector socket', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'ge-zero-socket-'));
  const path = join(directory, '.s.PGSQL.5432');
  const server = createServer(socket => socket.destroy());
  t.after(async () => {
    server.close();
    await rm(directory, {recursive: true, force: true});
  });
  server.listen(path);
  await once(server, 'listening');
  const environment = cloudSqlEnvironment(directory, 'zero@example.iam', 'ge');
  const previous = new Map(Object.keys(environment).map(key => [key, process.env[key]]));
  Object.assign(process.env, environment);
  t.after(() => {
    for (const [key, value] of previous) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
  const sql = pgClient(new LogContext('error'), environment.ZERO_UPSTREAM_DB!, 'socket-regression', {max: 1});
  const connected = once(server, 'connection', {signal: AbortSignal.timeout(2000)});
  const closed = assert.rejects(sql`SELECT 1`.execute());
  try {
    await connected;
    await closed;
  } finally {
    await sql.end();
  }
});

test('the connector dials the private address only when the environment says so', () => {
  assert.equal(cloudSqlIpType({}), 'PUBLIC');
  assert.equal(cloudSqlIpType({GE_API_CLOUD_SQL_IP_TYPE: 'public'}), 'PUBLIC');
  assert.equal(cloudSqlIpType({GE_API_CLOUD_SQL_IP_TYPE: 'private'}), 'PRIVATE');
  assert.throws(() => cloudSqlIpType({GE_API_CLOUD_SQL_IP_TYPE: 'psc'}), /public or private/);
});
