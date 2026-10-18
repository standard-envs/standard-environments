import {spawn} from 'node:child_process';
import {chmod, mkdir, mkdtemp, rm} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {queryServerPort, replicaDirectory} from './config.ts';
import {stopChildren} from './processes.ts';
import {AuthTypes, Connector, IpAddressTypes} from '@google-cloud/cloud-sql-connector';

/** Start Zero with its Cloud SQL connector and query server under one lifecycle. */
async function main(): Promise<void> {
  const connector = new Connector();
  const queryPort = queryServerPort();
  const dataDirectory = replicaDirectory();
  await mkdir(dataDirectory, {recursive: true, mode: 0o700});
  const operatorDirectory = await mkdtemp(join(dataDirectory, 'operators-'));
  const env = {...process.env, ZERO_APP_ID: 'ge_display', ZERO_APP_PUBLICATIONS: 'ge_zero_display',
    ZERO_ENABLE_TELEMETRY: 'false', ZERO_STORAGE_DB_TMP_DIR: operatorDirectory, ZERO_ENABLE_CRUD_MUTATIONS: 'false', ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5',
    ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: '5', ZERO_NUM_SYNC_WORKERS: '1',
    ZERO_QUERY_URL: `http://127.0.0.1:${queryPort}/query`, ZERO_MUTATE_URL: `http://127.0.0.1:${queryPort}/disabled`};
  if (process.env.GE_API_CLOUD_SQL_INSTANCE) {
    const socketDir = process.env.GE_ZERO_SOCKET_DIR ?? '/run/ge-zero';
    await mkdir(socketDir, {recursive: true, mode: 0o700});
    await chmod(socketDir, 0o700);
    await connector.startLocalProxy({instanceConnectionName: process.env.GE_API_CLOUD_SQL_INSTANCE,
      authType: AuthTypes.IAM, ipType: IpAddressTypes.PUBLIC,
      listenOptions: {path: join(socketDir, '.s.PGSQL.5432')}});
    const user = process.env.GE_ZERO_DATABASE_USER;
    const database = process.env.GE_ZERO_DATABASE_NAME;
    if (!user || !database) throw new Error('GE_ZERO_DATABASE_USER and GE_ZERO_DATABASE_NAME are required');
    const url = new URL(`postgresql://localhost/${encodeURIComponent(database)}`);
    url.username = user;
    url.searchParams.set('host', socketDir);
    url.searchParams.set('sslmode', 'disable');
    Object.assign(env, {ZERO_UPSTREAM_DB: url.href, ZERO_CVR_DB: url.href, ZERO_CHANGE_DB: url.href});
  } else {
    const url = new URL(process.env.ZERO_UPSTREAM_DB ?? '');
    if (!['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)) throw new Error('Non-local databases require the in-process Cloud SQL connector');
    if (!url.pathname.startsWith('/ge_test')) throw new Error('Local Zero requires a ge_test database');
  }
  const root = dirname(dirname(fileURLToPath(import.meta.url)));
  const children = [spawn(process.execPath, ['--experimental-strip-types', join(root, 'src/server.ts')], {env, stdio: 'inherit'}),
    spawn(process.execPath, [join(root, 'node_modules/@rocicorp/zero/out/zero/src/cli.js')], {env, stdio: 'inherit'})];
  let stopping = false;
  /** Stop every child before releasing connector sockets. */
  async function stop(code: number): Promise<void> {
    if (stopping) return;
    stopping = true;
    await stopChildren(children);
    connector.close();
    await rm(operatorDirectory, {recursive: true, force: true});
    process.exitCode = code;
  }
  process.on('SIGTERM', () => stop(0));
  process.on('SIGINT', () => stop(0));
  for (const child of children) {
    child.on('error', () => stop(1));
    child.on('exit', code => stop(code ?? 1));
  }
}
main().catch(error => {console.error(error); process.exit(1);});
