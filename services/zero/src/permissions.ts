import postgres from 'postgres';
import {HELD_DEADLINE_MS, type PermissionsReader} from './handler.ts';
import {RUN_WINDOW, type RunCountReader} from './queries.ts';

/** The reader's database client: the server ends a read at the request's deadline (`statement_timeout`), so a read the request
 *  stopped waiting for frees its connection. The server plans each read with its values, because a reused generic plan took 8 s (2026-12-09). */
export function readerClient(url: string, deadlineMs = HELD_DEADLINE_MS): postgres.Sql {
  // Review finding (a refused request's read can wait unsent in the client's queue and run later) leaves this as it is:
  // postgres 3.4.7 sends a read on an idle connection, else opens a closed one, else pipelines it on a busy one, and this timeout ends
  // it once sent. A read waits unsent only while its connection opens or every connection is full, the late read is one primary-key
  // select nobody takes, and a `cancel()` of a sent read names the backend, not the statement, so it could end another request's read.
  return postgres(url, {connection: {statement_timeout: deadlineMs, plan_cache_mode: 'force_custom_plan'}});
}

/** Read each list, generation, role and email by primary key from the upstream database, where the API's triggers keep the list current. */
export function permissionsReader(sql: postgres.Sql): PermissionsReader {
  return async (/** Read the account's stored list, generation, role and lower-cased email. */ userId) => {
    const [row] = await sql<{permissions: string[]; permissions_generation: string; role: string; email: string | null}[]>`SELECT permissions, permissions_generation, role, lower(email) AS email FROM public.users WHERE user_id = ${userId}`;
    return row ? {keys: row.permissions, permissionsGeneration: Number(row.permissions_generation), role: row.role, email: row.email}
      : {keys: [], role: '', email: null};
  };
}

/** Count each key's runs through the key index (`ix_run_list_keys_key`), and walk a list's runs through the submitted index
 *  (`ix_run_list_rows_submitted`) no further than *within* runs, each kept run found by the key table's primary key. */
export function runCountReader(sql: postgres.Sql): RunCountReader {
  return {
    keys: async (/** Count the stored runs each key holds. */ keys) => {
      const [row] = await sql<{keys: Record<string, number>}[]>`SELECT coalesce(json_object_agg(key, held), '{}') AS keys
        FROM (SELECT key, count(*) AS held FROM public.run_list_keys WHERE key IN ${sql(keys)} GROUP BY key) AS counted`;
      return row?.keys ?? {};
    },
    fills: async (/** Send all walks together under the reader's statement timeout. */ walks, viewerKeys) => {
      const probes = walks.map(/** An indexed walk and its slot in the result array. */ ({walk: {sets, order, since, start, grouped, includePurged}, within}, index) => {
        const [direction, bound] = order === 'desc' ? [sql`DESC`, sql`<=`] : [sql`ASC`, sql`>=`];
        // Review finding (whole-millisecond cursors miss microsecond timestamps) does not hold: Zero reads timestamptz as fractional
        // milliseconds (`timestampToFpMillis`), and to_timestamp of that over 1000 lands on the stored microsecond (Postgres's rounding, simulated on 2,000,000 timestamps, missed none).
        const at = /** The stored timestamp a Zero millisecond value names. */ (ms: number) => sql`to_timestamp(${ms}::float8 / 1000)`;
        return sql`${index === 0 ? sql`` : sql`,`} EXISTS (SELECT 1 FROM (SELECT job_id, grouped, purged FROM public.run_list_rows
          WHERE ${since === undefined ? sql`TRUE` : sql`submitted_at >= ${at(since)}`} AND ${start ? sql`submitted_at ${bound} ${at(start.submittedAt)}
            AND (submitted_at <> ${at(start.submittedAt)} OR job_id < ${start.jobId}::uuid)` : sql`TRUE`}
          ORDER BY submitted_at ${direction}, job_id DESC LIMIT ${within}) AS walked CROSS JOIN viewer
        WHERE ${grouped === undefined ? sql`TRUE` : sql`walked.grouped = ${grouped}`} AND ${includePurged ? sql`TRUE` : sql`NOT walked.purged`}
          ${sets.map(set => sql`AND EXISTS (SELECT 1 FROM public.run_list_keys AS held
          WHERE held.job_id = walked.job_id AND ${set.length === 1 ? sql`held.key = ${set[0]}` : sql`held.key = ANY(${sql.array(set)}::text[])`})`)}
          AND EXISTS (SELECT 1 FROM public.run_list_keys AS held WHERE held.job_id = walked.job_id AND held.key = ANY(viewer.keys))
          OFFSET ${RUN_WINDOW - 1})`;
      });
      const [row] = await sql<{fills: boolean[]}[]>`WITH viewer AS NOT MATERIALIZED (SELECT ${sql.array(viewerKeys)}::text[] AS keys)
        SELECT ARRAY[${probes}] AS fills`;
      return row.fills;
    },
  };
}
