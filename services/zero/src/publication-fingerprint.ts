import {createHash} from 'node:crypto';
import {mkdir, readFile, rm, writeFile} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import postgres from 'postgres';

export type PublicationRow = {tablename: string; attnames: string[]};
export const FINGERPRINT_FILE = 'published.fingerprint';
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
  return rows.map(row => ({tablename: row.tablename, attnames: [...row.attnames]}));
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
        const next = fingerprint(await publicationRows(name, sql));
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
    running ??= drain().finally(() => {
      running = undefined;
      if (dirty && !closed && !failure) wake();
    });
  }

  return {
    /** Finish LISTEN and every startup wake before choosing the replica fingerprint. */
    async start(): Promise<string> {
      await sql.listen(PUBLICATION_CHANNEL, payload => { if (payload === name) wake(); }, wake);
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

/** Delete the replica when the published tables changed since it was built; zero-cache then copies afresh. */
export async function reconcileReplica(replicaFile: string, current: string): Promise<'kept' | 'reset'> {
  const marker = join(dirname(replicaFile), FINGERPRINT_FILE);
  const recorded = await readFile(marker, 'utf8').then(text => text.trim(), () => undefined);
  if (recorded === current) return 'kept';
  await Promise.all(['', '-wal', '-shm'].map(suffix => rm(replicaFile + suffix, {force: true})));
  await mkdir(dirname(replicaFile), {recursive: true});
  await writeFile(marker, current + '\n');
  return 'reset';
}
