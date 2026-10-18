import {dirname} from 'node:path';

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

/** Keep writable operator databases beside the explicitly configured replica, outside /tmp. */
export function replicaDirectory(environment: NodeJS.ProcessEnv = process.env): string {
  if (!environment.ZERO_REPLICA_FILE) throw new Error('ZERO_REPLICA_FILE is required');
  return dirname(environment.ZERO_REPLICA_FILE);
}
