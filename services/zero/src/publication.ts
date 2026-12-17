import {schema as clientSchema} from './schema.ts';
import {EXTRA_SERVER_READS, PUBLICATION_OVERRIDES} from './publication-extensions.ts';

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

/** Optional overrides supplied by a composed build when generating `publication.json`. */
export type PublicationDocumentOptions = {
  publication?: string;
  zeroServerDbLogin?: string;
  serverReads?: readonly PublishedTable[];
};

/** The committed `publication.json` document for the current or composed client schema. */
export function publicationDocument(
  tables?: ClientTables,
  options?: PublicationDocumentOptions,
): {publication: string; zero_server_db_login: string; server_reads: PublishedTable[]; tables: PublishedTable[]} {
  const publication = options?.publication ?? PUBLICATION_OVERRIDES.publication ?? PUBLICATION_NAME;
  const zero_server_db_login = options?.zeroServerDbLogin ?? PUBLICATION_OVERRIDES.zeroServerDbLogin ?? ZERO_SERVER_DB_LOGIN;
  const server_reads = options?.serverReads ? [...options.serverReads] : [...SERVER_READS, ...EXTRA_SERVER_READS];
  return {publication, zero_server_db_login, server_reads, tables: publicationTables(tables)};
}
