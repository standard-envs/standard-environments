import {dirname} from 'node:path';
import {AUTH_RECHECK_SECONDS} from './auth-recheck.ts';
import {PUBLICATION_NAME} from './publication.ts';

/** The instance address to dial: private only when the environment says so. */
export function cloudSqlIpType(env: NodeJS.ProcessEnv): 'PUBLIC' | 'PRIVATE' {
  const value = (env.GE_API_CLOUD_SQL_IP_TYPE ?? 'public').toLowerCase();
  if (value !== 'public' && value !== 'private') throw new Error('GE_API_CLOUD_SQL_IP_TYPE must be public or private');
  return value === 'private' ? 'PRIVATE' : 'PUBLIC';
}

/** Configure the private connector socket for the pinned PostgreSQL driver's environment parser. */
export function cloudSqlEnvironment(socketDirectory: string, user: string, database: string): NodeJS.ProcessEnv {
  const url = new URL(`postgresql:///${encodeURIComponent(database)}`);
  url.searchParams.set('sslmode', 'disable');
  return {ZERO_UPSTREAM_DB: url.href, ZERO_CVR_DB: url.href, ZERO_CHANGE_DB: url.href,
    PGHOST: socketDirectory, PGPORT: '5432', PGUSER: user, PGUSERNAME: user};
}

/** Reserve Zero's public/cache and internal change-streamer ports before binding queries. */
export function queryServerPort(environment: NodeJS.ProcessEnv = process.env): number {
  const port = Number(environment.GE_ZERO_QUERY_PORT ?? 4870);
  const cachePort = Number(environment.ZERO_PORT ?? 4848);
  const streamerPort = Number(environment.ZERO_CHANGE_STREAMER_PORT ?? cachePort + 1);
  if (!Number.isInteger(port) || port < 1 || port > 65535 || [cachePort, streamerPort].includes(port)) {
    throw new Error('GE_ZERO_QUERY_PORT must be a valid port distinct from Zero cache/change-streamer ports');
  }
  return port;
}

/** Keep writable operator databases on the explicitly configured replica volume. */
export function replicaDirectory(environment: NodeJS.ProcessEnv = process.env): string {
  if (!environment.ZERO_REPLICA_FILE) throw new Error('ZERO_REPLICA_FILE is required');
  return dirname(environment.ZERO_REPLICA_FILE);
}

/** The path the query server answers and zero-cache is told to call. */
export const QUERY_PATH = '/query';

/** The path of zero-cache's mutate URL; the query server serves no route for it, so a mutation gets a 404. */
export const MUTATE_PATH = '/disabled';

/** Deflate zero-cache's WebSocket frames unless the operator set the flag or its options. A cold 1,749-part board went
 *  from 10.1 MB to 0.67 MB on the wire at level 3 (okf/architectures/zero-display-sync.md, "Wire size"). */
export function transportEnvironment(environment: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  // An empty operator value is still the operator's, as for every other ZERO_* variable the launcher passes through.
  return {
    ZERO_WEBSOCKET_COMPRESSION: environment.ZERO_WEBSOCKET_COMPRESSION ?? 'true',
    ZERO_WEBSOCKET_COMPRESSION_OPTIONS: environment.ZERO_WEBSOCKET_COMPRESSION_OPTIONS ?? '{"zlibDeflateOptions":{"level":3}}',
  };
}

/** Build the environment both Zero children start with: the operator's values, then the launcher's fixed settings. */
export function zeroEnvironment(environment: NodeJS.ProcessEnv, operatorDirectory: string, queryPort: number): NodeJS.ProcessEnv {
  // Both auth timers stay until a server-side invalidation hook replaces them (Code rule 11).
  // polling-allowed: security ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS Zero's allow-list re-check
  // polling-allowed: security ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS Zero's query re-transform
  return {...environment, ZERO_APP_ID: 'ge_display', ZERO_APP_PUBLICATIONS: PUBLICATION_NAME,
    ZERO_ENABLE_TELEMETRY: 'false', ...storageEnvironment(operatorDirectory), ...transportEnvironment(environment),
    ZERO_ENABLE_CRUD_MUTATIONS: 'false', ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS: '5',
    ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS: String(AUTH_RECHECK_SECONDS), ZERO_NUM_SYNC_WORKERS: '1',
    ZERO_QUERY_URL: `http://127.0.0.1:${queryPort}${QUERY_PATH}`, ZERO_MUTATE_URL: `http://127.0.0.1:${queryPort}${MUTATE_PATH}`};
}

/** Keep SQLite spill files and operator databases on the replica disk. */
export function storageEnvironment(directory: string): NodeJS.ProcessEnv {
  return {ZERO_STORAGE_DB_TMP_DIR: directory, SQLITE_TMPDIR: directory, TMPDIR: directory};
}
