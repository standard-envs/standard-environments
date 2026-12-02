import {spawn} from 'node:child_process';
import {chmod, mkdir, mkdtemp, rm} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {cloudSqlEnvironment, cloudSqlIpType, queryServerPort, replicaDirectory, zeroEnvironment} from './config.ts';
import {stopChildren} from './processes.ts';
import {AuthTypes, Connector, IpAddressTypes} from '@google-cloud/cloud-sql-connector';
import {serveCloudSql, type CloudSqlProxy} from './cloud-sql-proxy.ts';
import {PUBLICATION_NAME} from './publication.ts';
import {publicationConnection, reconcileReplica, watchPublication, type PublicationOptions} from './publication-fingerprint.ts';

/** Start Zero with its Cloud SQL connector and query server under one lifecycle. */
async function main(): Promise<void> {
  const connector = new Connector();
  const queryPort = queryServerPort();
  const dataDirectory = replicaDirectory();
  await mkdir(dataDirectory, {recursive: true, mode: 0o700});
  const operatorDirectory = await mkdtemp(join(dataDirectory, 'operators-'));
  // One env for both children: the query server never reads the ZERO_WEBSOCKET_* names.
  const env = zeroEnvironment(process.env, operatorDirectory, queryPort);
  let upstream: PublicationOptions;
  let proxy: CloudSqlProxy | undefined;
  if (process.env.GE_API_CLOUD_SQL_INSTANCE) {
    const socketDir = process.env.GE_ZERO_SOCKET_DIR ?? '/run/ge-zero';
    await mkdir(socketDir, {recursive: true, mode: 0o700});
    await chmod(socketDir, 0o700);
    const {stream} = await connector.getOptions({instanceConnectionName: process.env.GE_API_CLOUD_SQL_INSTANCE,
      authType: AuthTypes.IAM, ipType: IpAddressTypes[cloudSqlIpType(process.env)]});
    proxy = await serveCloudSql(join(socketDir, '.s.PGSQL.5432'), stream);
    const user = process.env.GE_ZERO_DATABASE_USER;
    const database = process.env.GE_ZERO_DATABASE_NAME;
    if (!user || !database) throw new Error('GE_ZERO_DATABASE_USER and GE_ZERO_DATABASE_NAME are required');
    Object.assign(env, cloudSqlEnvironment(socketDir, user, database));
    upstream = {path: join(socketDir, '.s.PGSQL.5432'), username: user, database, ssl: false};
  } else {
    const url = new URL(process.env.ZERO_UPSTREAM_DB ?? '');
    if (!['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)) throw new Error('Non-local databases require the in-process Cloud SQL connector');
    if (!url.pathname.startsWith('/ge_test')) throw new Error('Local Zero requires a ge_test database');
    upstream = {url: url.href};
  }
  const children: ReturnType<typeof spawn>[] = [];
  let stopping = false;
  /** Stop every child before releasing connector sockets. */
  async function stop(code: number): Promise<void> {
    if (stopping) return;
    stopping = true;
    proxy?.shuttingDown();
    await publication.close();
    await stopChildren(children);
    // Neither await above rejects (stopChildren waits on exit events, postgres.js end() resolves),
    // so the proxy and connector always close here; the review finding asking for try/finally does not hold.
    proxy?.close();
    connector.close();
    await rm(operatorDirectory, {recursive: true, force: true});
    process.exitCode = code;
  }
  const publication = watchPublication(PUBLICATION_NAME, publicationConnection(upstream), /** Stop Zero after a committed publication change. */ () => {
    console.log('published tables changed: restarting to resync');
    void stop(1);
  }, /** Stop Zero after a failed publication read. */ error => {
    console.error('publication read failed: restarting', error);
    void stop(1);
  });
  process.on('SIGTERM', () => stop(0));
  process.on('SIGINT', () => stop(0));
  // Zero compares publication names only; a changed table/column set needs a fresh replica.
  const replicaFile = process.env.ZERO_REPLICA_FILE!;
  let published: string;
  try {
    published = await publication.start();
  } catch (error) {
    if (stopping) return;
    await stop(1);
    throw error;
  }
  if (stopping) return;
  if (await reconcileReplica(replicaFile, published) === 'reset') console.log(`published tables changed: replica ${replicaFile} deleted, zero-cache will copy afresh`);
  if (stopping) return;
  const root = dirname(dirname(fileURLToPath(import.meta.url)));
  children.push(spawn(process.execPath, ['--experimental-strip-types', join(root, 'src/server.ts')], {env, stdio: 'inherit'}),
    spawn(process.execPath, [join(root, 'node_modules/@rocicorp/zero/out/zero/src/cli.js')], {env, stdio: 'inherit'}));
  for (const child of children) {
    child.on('error', () => stop(1));
    child.on('exit', code => stop(code ?? 1));
  }
}
main().catch(error => {console.error(error); process.exit(1);});
