import {createHash} from 'node:crypto';
import {mkdir, readFile, rm, writeFile} from 'node:fs/promises';
import {dirname, join} from 'node:path';
import postgres from 'postgres';

export type PublicationRow = {tablename: string; attnames: string[]};
export const FINGERPRINT_FILE = 'published.fingerprint';

/** A stable digest of which tables and columns a publication holds, whatever order Postgres lists them. */
export function fingerprint(rows: PublicationRow[]): string {
  const sorted = rows.map(row => [row.tablename, [...row.attnames].sort()] as const).sort((a, b) => a[0].localeCompare(b[0]));
  return createHash('sha256').update(JSON.stringify(sorted)).digest('hex');
}

/** The publication's tables and columns, read through the given connection options. */
export async function readPublication(name: string, options: postgres.Options<{}> & {url?: string}): Promise<PublicationRow[]> {
  const {url, ...rest} = options;
  const sql = url ? postgres(url, rest) : postgres(rest);
  try {
    const rows = await sql<PublicationRow[]>`SELECT tablename, attnames FROM pg_publication_tables WHERE pubname = ${name} AND schemaname = 'public'`;
    return rows.map(row => ({tablename: row.tablename, attnames: [...row.attnames]}));
  } finally {
    await sql.end({timeout: 5});
  }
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
