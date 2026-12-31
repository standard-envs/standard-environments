import type postgres from 'postgres';
import {ZERO_APP_ID} from './config.ts';

/** Zero's own schema: its app id and shard 0. */
const SHARD = `"${ZERO_APP_ID}_0"`;
/** Where Zero keeps its change log and what it has yet to copy. */
const CHANGES = `"${ZERO_APP_ID}_0/cdc"`;
/** The shard schema version the pinned Zero migrates to (`change-source/pg/schema/init.js`), held to the package by a test. */
export const SHARD_SCHEMA_VERSION = 32;

/** A PostgreSQL identifier, quoted; postgres.js would split a login at its dots. */
const quote = (name: string) => `"${name.replaceAll('"', '""')}"`;

type Schema = {tables: {schema: string; name: string; columns: Record<string, unknown>}[]};
/** The table and column names of a published list; a type change moves the generation, and an index needs no copy. */
const names = ({tables}: Schema) => JSON.stringify(tables.map(table => [table.schema, table.name, ...Object.keys(table.columns).sort()].join()).sort());

/** Let a release add tables while Zero runs: Zero applies the changes it is told of, and the migrator may tell it.
 *  Detection is off for a shard Zero will upgrade, whose event-trigger setup fails under this login when it is on. */
export async function openShard(sql: postgres.Sql): Promise<void> {
  // Only additions depend on this, so an error is logged and never stops live sync.
  await sql.begin(/** Set detection and the migrator's grants together. */ async tx => {
    const [{exists}] = await tx.unsafe(`SELECT to_regclass('${SHARD}."versionHistory"') IS NOT NULL AS exists`);
    if (!exists) return;
    const [row] = await tx.unsafe(`SELECT "dataVersion" AS version FROM ${SHARD}."versionHistory"`);
    const current = row?.version === SHARD_SCHEMA_VERSION;
    const [{on}] = await tx.unsafe(`SELECT "ddlDetection" AS on FROM ${SHARD}."shardConfig"`);
    await tx.unsafe(`UPDATE ${SHARD}."shardConfig" SET "ddlDetection" = ${current}`);
    if (!current) return;
    // With detection on, Zero holds the list it was told of last; before that, the one its replicas were copied with.
    // Any other list was announced by nobody and would crash Zero at every start, so set Zero's own flag to copy afresh.
    const [{now, told, copied}] = await tx.unsafe(`SELECT ${SHARD}.schema_specs() AS now, (SELECT current FROM ${SHARD}."publishedSchema") AS told,
      (SELECT coalesce(json_agg("initialSchema") FILTER (WHERE "initialSchema" IS NOT NULL), '[]') FROM ${SHARD}.replicas) AS copied`);
    const held: Schema[] = on ? [told] : copied;
    const known = held.every(/** Whether Zero holds today's list. */ list => names(list) === names(now));
    if (!known) await tx.unsafe(`UPDATE ${CHANGES}."replicationConfig" SET "resetRequired" = true`);
    await tx.unsafe(`UPDATE ${SHARD}."publishedSchema" SET current = ${SHARD}.schema_specs()`);
    // The migrator owns the revision table; `converge` in zero_publication.py uses these grants.
    const [{owner}] = await tx.unsafe(`SELECT pg_get_userbyid(relowner) AS owner FROM pg_class WHERE oid = 'public.zero_publication_revisions'::regclass`);
    const migrator = quote(owner);
    await tx.unsafe(`GRANT USAGE ON SCHEMA ${SHARD} TO ${migrator}`);
    await tx.unsafe(`GRANT SELECT, UPDATE ON ${SHARD}."publishedSchema" TO ${migrator}`);
    await tx.unsafe(`GRANT SELECT ON ${SHARD}."shardConfig" TO ${migrator}`);
    // Converge keeps a table's copy permissions while Zero lists it here. Zero creates the list after its first full copy.
    const [{pending}] = await tx.unsafe(`SELECT to_regclass('${CHANGES}."backfilling"') IS NOT NULL AS pending`);
    if (!pending) return;
    await tx.unsafe(`GRANT USAGE ON SCHEMA ${CHANGES} TO ${migrator}`);
    await tx.unsafe(`GRANT SELECT ON ${CHANGES}."backfilling" TO ${migrator}`);
  }).catch(/** Leave Zero to start as it is. */ error => console.error('could not open Zero to changes in place', error));
}
