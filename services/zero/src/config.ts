import {dirname} from 'node:path';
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

/** The app id zero-cache runs as, which names its schemas in Postgres. */
export const ZERO_APP_ID = 'ge_display';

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

/** zero-cache's two auth timers, which no Zero child starts with, whatever the operator's environment holds. */
const AUTH_INTERVALS = ['ZERO_AUTH_REVALIDATE_INTERVAL_SECONDS', 'ZERO_AUTH_RETRANSFORM_INTERVAL_SECONDS'];

// Review note: Code rule 12 requires the incident date beside this cap (2026-12-01 STA-165: 1,205 ms and 1,046 ms startup lag on ge-dev-zero).
const STARTUP_LAG_READINESS_THRESHOLD_MS = '5000';

// Zero takes over when its serving copy connects or this delay ends. At the 15 s default the delay ended first, and three
// standbys purged rows their 27-31 s copies needed and exited (2026-12-08, STA-683). 600 s is set-zero-release.sh's limit.
const TAKEOVER_DELAY_MS = '600000';

/** Resume the lone Recreate replica immediately, count its startup lag report as ready and let its copy start the takeover, unless overridden. */
export function swapEnvironment(environment: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  // An empty operator value falls back to Zero's defaults, matching transportEnvironment.
  // 0 ms grace assumes one Recreate container; a multi-replica setup needs the upstream default.
  return {
    ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS:
      environment.ZERO_UPSTREAM_PG_RESUME_ORPHANED_SLOT_GRACE_PERIOD_MS ?? '0',
    ZERO_REPLICATION_LAG_INITIAL_READINESS_THRESHOLD_MS:
      environment.ZERO_REPLICATION_LAG_INITIAL_READINESS_THRESHOLD_MS ?? STARTUP_LAG_READINESS_THRESHOLD_MS,
    ZERO_CHANGE_STREAMER_STARTUP_DELAY_MS: environment.ZERO_CHANGE_STREAMER_STARTUP_DELAY_MS ?? TAKEOVER_DELAY_MS,
  };
}

/** Build the environment both Zero children start with: the operator's values, then the launcher's settings,
 *  where one sync worker is the default unless the operator sets a count. */
export function zeroEnvironment(environment: NodeJS.ProcessEnv, operatorDirectory: string, queryPort: number): NodeJS.ProcessEnv {
  // Neither auth interval is set or passed through: zero-cache keeps its own 300 s token check, and a changed
  // permission list reaches an open view by event, the tab's fresh token (`viewer.generation`).
  // Review finding (a tab that ignores the event keeps its rows up to 300 s, where the timer took 5 s) stands as
  // planned (STA-69, Revocation): the timers were the polling this work removes (Code rule 10); REST refuses at once.
  const inherited = Object.fromEntries(Object.entries(environment).filter(([name]) => !AUTH_INTERVALS.includes(name)));
  return {...inherited, ZERO_APP_ID, ZERO_APP_PUBLICATIONS: PUBLICATION_NAME,
    ZERO_ENABLE_TELEMETRY: 'false', ...storageEnvironment(operatorDirectory), ...transportEnvironment(environment),
    ...swapEnvironment(environment), ZERO_ENABLE_CRUD_MUTATIONS: 'false',
    ZERO_NUM_SYNC_WORKERS: environment.ZERO_NUM_SYNC_WORKERS ?? '1',
    ZERO_QUERY_URL: `http://127.0.0.1:${queryPort}${QUERY_PATH}`, ZERO_MUTATE_URL: `http://127.0.0.1:${queryPort}${MUTATE_PATH}`};
}

/** Run Zero on the publication's generation, so replicas copied before a change are never restored. */
export function epochEnvironment(generation: string): NodeJS.ProcessEnv {
  return {ZERO_UPSTREAM_PG_REPLICATION_EPOCH: generation};
}

/** Keep SQLite spill files and operator databases on the replica disk. */
export function storageEnvironment(directory: string): NodeJS.ProcessEnv {
  return {ZERO_STORAGE_DB_TMP_DIR: directory, SQLITE_TMPDIR: directory, TMPDIR: directory};
}
