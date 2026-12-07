import {schema as clientSchema} from './schema.ts';

/** The Postgres publication zero-cache replicates from (`ZERO_APP_PUBLICATIONS`). */
export const PUBLICATION_NAME = 'ge_zero_display';
/** The Zero server's existing Cloud SQL IAM database login; it is granted the published columns. */
export const ZERO_SERVER_DB_LOGIN = 'ge-dev-zero@general-envs-poc-20260824.iam';

export type PublishedTable = {table: string; columns: string[]};
/** What the query server reads with its own login: a viewer's stored permission list and email, which no browser is sent from `users`, and role, also published for names (`permissions.ts`).
 *  `publication.json` carries all three in server_reads; the list and the email are in no publication, so a release that changes it applies the grant. */
export const SERVER_READS: PublishedTable[] = [{table: 'users', columns: ['user_id', 'permissions', 'role', 'email']}];
type ClientTables = Record<string, {serverName?: string; columns: Record<string, {type: string; serverName?: string}>}>;

/** Every table and column the client schema names, as upstream Postgres calls them, sorted. */
export function publicationTables(tables: ClientTables = clientSchema.tables): PublishedTable[] {
  return Object.entries(tables)
    .map(([key, spec]) => ({table: spec.serverName ?? key,
      columns: Object.entries(spec.columns).map(([name, column]) => column.serverName ?? name).sort()}))
    .sort((a, b) => a.table.localeCompare(b.table));
}

/** The committed `publication.json` document for the current client schema. */
export function publicationDocument(tables?: ClientTables):
  {publication: string; zero_server_db_login: string; server_reads: PublishedTable[]; tables: PublishedTable[]} {
  return {publication: PUBLICATION_NAME, zero_server_db_login: ZERO_SERVER_DB_LOGIN, server_reads: SERVER_READS, tables: publicationTables(tables)};
}
