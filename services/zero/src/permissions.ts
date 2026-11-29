import postgres from 'postgres';
import {HELD_DEADLINE_MS, type PermissionsReader} from './handler.ts';

/** The reader's database client: the server ends a read at the request's own deadline (`statement_timeout`),
 *  so a read the request stopped waiting for gives its connection back. */
export function readerClient(url: string, deadlineMs = HELD_DEADLINE_MS): postgres.Sql {
  // Review finding (a refused request's read waits in the client's queue and runs later) stands as built: a busy
  // connection is sent the read at once (pipelined, postgres 3.4.7), so this timeout bounds it at the server; one waits
  // unsent only while no connection is open or every pipeline is full, and a `cancel()` names the backend, not the
  // statement, so it could end another request's read.
  return postgres(url, {connection: {statement_timeout: deadlineMs}});
}

/** Read each list by primary key from the upstream database, where the API's triggers keep it current. */
export function permissionsReader(sql: postgres.Sql): PermissionsReader {
  return async userId => {
    const rows = await sql<{permissions: string[]}[]>`SELECT permissions FROM public.users WHERE user_id = ${userId}`;
    return rows[0]?.permissions ?? [];
  };
}
