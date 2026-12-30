import type postgres from 'postgres';
import {ZERO_APP_ID} from './config.ts';

/** Zero's own schema: its app id and shard 0. */
const SHARD = `"${ZERO_APP_ID}_0"`;
/** The shard schema version the pinned Zero migrates to (`change-source/pg/schema/init.js`), held to the package by a test. */
export const SHARD_SCHEMA_VERSION = 32;

/** A PostgreSQL identifier, quoted; postgres.js would split a login at its dots. */
const quote = (name: string) => `"${name.replaceAll('"', '""')}"`;

/** Let a release add tables while Zero runs: Zero applies the changes it is told of, and the migrator may tell it.
 *  Detection is off for a shard Zero will upgrade, whose event-trigger setup fails under this login when it is on. */
export async function openShard(sql: postgres.Sql): Promise<void> {
  // Only additions depend on this, so an error is logged and never stops live sync.
  await sql.begin(/** Set detection and the migrator's grants together. */ async tx => {
    const [{exists}] = await tx.unsafe(`SELECT to_regclass('${SHARD}."versionHistory"') IS NOT NULL AS exists`);
    if (!exists) return;
    const [row] = await tx.unsafe(`SELECT "dataVersion" AS version FROM ${SHARD}."versionHistory"`);
    const current = row?.version === SHARD_SCHEMA_VERSION;
    await tx.unsafe(`UPDATE ${SHARD}."shardConfig" SET "ddlDetection" = ${current}`);
    if (!current) return;
    // The migrator owns the revision table; `converge` in zero_publication.py uses these grants.
    const [{owner}] = await tx.unsafe(`SELECT pg_get_userbyid(relowner) AS owner FROM pg_class WHERE oid = 'public.zero_publication_revisions'::regclass`);
    const migrator = quote(owner);
    await tx.unsafe(`GRANT USAGE ON SCHEMA ${SHARD} TO ${migrator}`);
    await tx.unsafe(`GRANT SELECT, UPDATE ON ${SHARD}."publishedSchema" TO ${migrator}`);
    await tx.unsafe(`GRANT SELECT ON ${SHARD}."shardConfig" TO ${migrator}`);
  }).catch(/** Leave Zero to start as it is. */ error => console.error('could not open Zero to changes in place', error));
}
