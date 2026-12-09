import postgres from 'postgres';
import {HELD_DEADLINE_MS, type PermissionsReader, type RunCountReader} from './handler.ts';

/** The reader's database client: the server ends a read at the request's own deadline (`statement_timeout`),
 *  so a read the request stopped waiting for gives its connection back. */
export function readerClient(url: string, deadlineMs = HELD_DEADLINE_MS): postgres.Sql {
  // Review finding (a refused request's read can wait unsent in the client's queue and run later) leaves this as it is:
  // a busy connection is sent the read at once (pipelined, postgres 3.4.7) and this timeout ends it there; one waits
  // unsent only while every connection is opening or full, the late read is one primary-key select nobody takes, and a
  // `cancel()` of a sent read names the backend, not the statement, so it could end another request's read.
  return postgres(url, {connection: {statement_timeout: deadlineMs}});
}

/** Read each list, role and email by primary key from the upstream database, where the API's triggers keep the list current. */
export function permissionsReader(sql: postgres.Sql): PermissionsReader {
  return async (/** Read the account's stored list, role and lower-cased email. */ userId) => {
    const rows = await sql<{permissions: string[]; role: string; email: string | null}[]>`SELECT permissions, role, lower(email) AS email FROM public.users WHERE user_id = ${userId}`;
    return {keys: rows[0]?.permissions ?? [], role: rows[0]?.role ?? '', email: rows[0]?.email ?? null};
  };
}

// Review finding (counts share the permission reads' connections) left as is: each count is one range of `ix_run_list_keys_key`,
// and no measured incident shows the shared pool running short.
/** Count each key's runs through the key index (`ix_run_list_keys_key`) and read the run table's size as Postgres last estimated it;
 *  until Postgres has made that estimate the reader returns no counts, so the planner picks. */
export function runCountReader(sql: postgres.Sql): RunCountReader {
  return async (/** Count the stored runs each key holds. */ keys) => {
    const [row] = await sql<{runs: string | null; keys: Record<string, number>}[]>`SELECT
      (SELECT reltuples::bigint FROM pg_class WHERE oid = 'public.run_list_rows'::regclass) AS runs,
      (SELECT coalesce(json_object_agg(key, held), '{}') FROM (SELECT key, count(*) AS held FROM public.run_list_keys
        WHERE key IN ${sql(keys)} GROUP BY key) AS counted) AS keys`;
    const runs = Number(row?.runs ?? 0);
    return runs > 0 ? {runs, keys: row.keys} : undefined;
  };
}
