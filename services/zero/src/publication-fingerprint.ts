import {createHash} from 'node:crypto';
import {mkdir, readFile, rm, writeFile} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import postgres from 'postgres';
import {FINGERPRINT_FILE, planReplica} from './publication-lifecycle.ts';
export {FINGERPRINT_FILE} from './publication-lifecycle.ts';

export type PublicationRow = {tablename: string; attnames: string[]};
export const PUBLICATION_CHANNEL = 'ge_zero_publication_changed';
export type PublicationOptions = postgres.Options<{}> & {url?: string};

/** Open publication reads and LISTEN through the launcher's existing upstream. */
export function publicationConnection(options: PublicationOptions): postgres.Sql {
  const {url, ...rest} = options;
  return url ? postgres(url, rest) : postgres(rest);
}

/** A stable digest of which tables and columns a publication holds, whatever order Postgres lists them. */
export function fingerprint(rows: PublicationRow[]): string {
  const sorted = rows.map(row => [row.tablename, [...row.attnames].sort()] as const).sort((a, b) => a[0].localeCompare(b[0]));
  return createHash('sha256').update(JSON.stringify(sorted)).digest('hex');
}

/** The publication's tables and columns, read through the given connection options. */
export async function readPublication(name: string, options: PublicationOptions): Promise<PublicationRow[]> {
  const sql = publicationConnection(options);
  try {
    return await publicationRows(name, sql);
  } finally {
    await sql.end({timeout: 5});
  }
}

/** Read the same durable table/column snapshot for startup and committed changes. */
async function publicationRows(name: string, sql: postgres.Sql): Promise<PublicationRow[]> {
  const rows = await sql<PublicationRow[]>`SELECT tablename, attnames FROM pg_publication_tables WHERE pubname = ${name} AND schemaname = 'public'`;
  return rows.map(/** Copy the publication table and column names. */ row => ({tablename: row.tablename, attnames: [...row.attnames]}));
}

/** Read publication content and its durable generation in one database snapshot. */
async function publicationState(name: string, sql: postgres.Sql): Promise<string> {
  const rows = await sql<{generation: string; tablename: string | null; attnames: string[] | null}[]>`
    SELECT r.generation::text AS generation, p.tablename, p.attnames
    FROM public.zero_publication_revisions r
    LEFT JOIN pg_publication_tables p ON p.pubname = r.name AND p.schemaname = 'public'
    WHERE r.name = ${name}`;
  if (!rows.length) throw new Error(`missing publication generation: ${name}`);
  const tables = rows.flatMap(/** Exclude an empty publication row or copy its table. */ row => row.tablename === null ? [] : [{tablename: row.tablename, attnames: [...row.attnames!]}]);
  return `${fingerprint(tables)}:${rows[0].generation}`;
}

/** Subscribe before reading; reconnects and commits coalesce into serialized snapshots. */
export function watchPublication(name: string, sql: postgres.Sql, changed: () => void, failed: (error: unknown) => void): {
  start(): Promise<string>; close(): Promise<void>;
} {
  let closed = false;
  let ready = false;
  let dirty = false;
  let current: string | undefined;
  let failure: unknown;
  let running: Promise<void> | undefined;

  /** Drain another snapshot when a commit or reconnect arrived during a read. */
  async function drain(): Promise<void> {
    try {
      while (dirty && !closed) {
        dirty = false;
        const next = await publicationState(name, sql);
        if (closed) return;
        if (ready && next !== current) changed();
        current = next;
      }
    } catch (error) {
      failure = error;
      if (ready && !closed) failed(error);
    }
  }

  /** Remember wakes without issuing overlapping reads or a quiet recovery timer. */
  function wake(): void {
    if (closed || failure) return;
    dirty = true;
    running ??= drain().finally(/** Clear the completed drain and schedule any remaining wake. */ () => {
      running = undefined;
      if (dirty && !closed && !failure) wake();
    });
  }

  return {
    /** Finish LISTEN and every startup wake before choosing the replica fingerprint. */
    async start(): Promise<string> {
      await sql.listen(PUBLICATION_CHANNEL, /** Wake only for the watched publication. */ payload => { if (payload === name) wake(); }, wake);
      while (running) await running;
      if (failure) throw failure;
      ready = true;
      return current!;
    },
    /** Close the listener and read connection before connector cleanup. */
    async close(): Promise<void> {
      closed = true;
      await sql.end({timeout: 5});
    },
  };
}

export type ReplicaOperations = {
  read(path: string): Promise<string>;
  remove(path: string): Promise<unknown>;
  mkdir(path: string): Promise<unknown>;
  write(path: string, contents: string): Promise<unknown>;
};

const replicaOperations: ReplicaOperations = {
  /** Read the existing fingerprint marker. */
  read: path => readFile(path, 'utf8'),
  /** Remove a stale replica file if it exists. */
  remove: path => rm(path, {force: true}),
  /** Create the directory for the new marker. */
  mkdir: directory => mkdir(directory, {recursive: true}),
  /** Store the selected publication marker. */
  write: (path, contents) => writeFile(path, contents),
};

/** Delete the replica when the published tables changed since it was built. Every writer moves the generation with them,
 *  and that new epoch makes zero-cache copy afresh. */
export async function reconcileReplica(replicaFile: string, current: string, ops: ReplicaOperations = replicaOperations): Promise<'kept' | 'reset'> {
  const marker = join(dirname(replicaFile), FINGERPRINT_FILE);
  const recorded = await ops.read(marker).then(/** Trim the saved marker. */ text => text.trim(), /** Treat any read error as an absent marker. */ () => undefined);
  const plan = planReplica(replicaFile, recorded, current);
  if (!plan) return 'kept';
  await Promise.all(plan.remove.map(/** Remove one stale replica file. */ file => ops.remove(file)));
  await ops.mkdir(plan.directory);
  await ops.write(plan.marker, plan.contents);
  return 'reset';
}
