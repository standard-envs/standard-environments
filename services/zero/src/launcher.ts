import {spawn} from 'node:child_process';
import {chmod, mkdir, rm} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {cloudSqlEnvironment, cloudSqlIpType, epochEnvironment, queryServerPort, replicaDirectory, zeroEnvironment} from './config.ts';
import {stopChildren} from './processes.ts';
import {makeOperatorDirectory} from './operator-directory.ts';
import {Connector} from '@google-cloud/cloud-sql-connector';
import {serveConnector, type CloudSqlProxy} from './cloud-sql-proxy.ts';
import {PUBLICATION_NAME} from './publication.ts';
import {publicationConnection, reconcileReplica, watchPublication, type PublicationOptions} from './publication-fingerprint.ts';
import {createStopper, startReconciled} from './publication-lifecycle.ts';
import {openShard} from './in-place.ts';

/** Start Zero with its Cloud SQL connector and query server under one lifecycle. */
async function main(): Promise<void> {
  const connector = new Connector();
  const queryPort = queryServerPort();
  const dataDirectory = replicaDirectory();
  await mkdir(dataDirectory, {recursive: true, mode: 0o700});
  const operatorDirectory = await makeOperatorDirectory(dataDirectory);
  // One env for both children: the query server never reads the ZERO_WEBSOCKET_* names.
  const env = zeroEnvironment(process.env, operatorDirectory, queryPort);
  let upstream: PublicationOptions;
  let proxy: CloudSqlProxy | undefined;
  if (process.env.GE_API_CLOUD_SQL_INSTANCE) {
    const socketDir = process.env.GE_ZERO_SOCKET_DIR ?? '/run/ge-zero';
    await mkdir(socketDir, {recursive: true, mode: 0o700});
    await chmod(socketDir, 0o700);
    const served = await serveConnector(connector, process.env.GE_API_CLOUD_SQL_INSTANCE, cloudSqlIpType(process.env), socketDir);
    proxy = served.proxy;
    const user = process.env.GE_ZERO_DATABASE_USER;
    const database = process.env.GE_ZERO_DATABASE_NAME;
    if (!user || !database) throw new Error('GE_ZERO_DATABASE_USER and GE_ZERO_DATABASE_NAME are required');
    Object.assign(env, cloudSqlEnvironment(socketDir, user, database));
    upstream = {path: served.path, username: user, database, ssl: false};
  } else {
    const url = new URL(process.env.ZERO_UPSTREAM_DB ?? '');
    if (!['localhost', '127.0.0.1', '[::1]'].includes(url.hostname)) throw new Error('Non-local databases require the in-process Cloud SQL connector');
    if (!url.pathname.startsWith('/ge_test')) throw new Error('Local Zero requires a ge_test database');
    upstream = {url: url.href};
  }
  const children: ReturnType<typeof spawn>[] = [];
  const {stop, isStopping} = createStopper({
    /** Mark the optional connector proxy as shutting down. */
    proxyShutdown() {proxy?.shuttingDown();},
    /** Close the listener before releasing its connector. */
    closePublication() {return publication.close();},
    /** Wait for every child to exit. */
    stopChildren() {return stopChildren(children);},
    /** Release the optional proxy after the children exit. */
    closeProxy() {proxy?.close();},
    /** Release the Cloud SQL connector. */
    closeConnector() {connector.close();},
    /** Remove the private operator socket directory. */
    removeOperator() {return rm(operatorDirectory, {recursive: true, force: true});},
    /** Preserve the stop reason as the launcher's exit code. */
    setExitCode(code) {process.exitCode = code;},
  });
  const publication = watchPublication(PUBLICATION_NAME, publicationConnection(upstream), /** Stop Zero after a committed publication change. */ () => {
    console.log('published tables changed: restarting to resync');
    void stop(1);
  }, /** Stop Zero after a failed publication read. */ error => {
    console.error('publication read failed: restarting', error);
    void stop(1);
  });
  process.on('SIGTERM', () => stop(0));
  process.on('SIGINT', () => stop(0));
  // Zero compares publication names only; a change it did not apply in place needs a fresh replica.
  const replicaFile = process.env.ZERO_REPLICA_FILE!;
  let published: string;
  try {
    published = await publication.start();
    const shard = publicationConnection(upstream);
    try {await openShard(shard);} finally {await shard.end({timeout: 5});}
  } catch (error) {
    if (isStopping()) return;
    await stop(1);
    throw error;
  }
  await startReconciled(isStopping, /** Set the publication epoch and reconcile before either child starts. */ () => {
    Object.assign(env, epochEnvironment(published));
    return reconcileReplica(replicaFile, published);
  },
  /** Report a reset before checking whether shutdown started. */ result => {
    if (result === 'reset') console.log(`published tables changed: replica ${replicaFile} deleted, zero-cache will copy afresh`);
  }, /** Start and supervise both children. */ () => {
    const root = dirname(dirname(fileURLToPath(import.meta.url)));
    children.push(spawn(process.execPath, ['--experimental-strip-types', join(root, 'src/server.ts')], {env, stdio: 'inherit'}),
      spawn(process.execPath, [join(root, 'node_modules/@rocicorp/zero/out/zero/src/cli.js')], {env, stdio: 'inherit'}));
    for (const child of children) {
      child.on('error', /** Stop on a child startup error. */ () => stop(1));
      child.on('exit', /** Stop when either child exits. */ code => stop(code ?? 1));
    }
  });
}
main().catch(error => {console.error(error); process.exit(1);});
