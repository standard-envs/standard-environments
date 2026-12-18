import {schema as clientSchema} from './schema.ts';
import {EXTRA_SERVER_READS, PUBLICATION_OVERRIDES} from './publication-extensions.ts';

const CORE_PUBLICATION_NAME = 'ge_zero_display';
const CORE_ZERO_SERVER_DB_LOGIN = 'ge-dev-zero@general-envs-poc-20260824.iam';

/** The active Postgres publication zero-cache replicates and watches (`ZERO_APP_PUBLICATIONS`). */
export const PUBLICATION_NAME = PUBLICATION_OVERRIDES.publication ?? CORE_PUBLICATION_NAME;
/** The active Zero server Cloud SQL IAM database login granted the published columns. */
export const ZERO_SERVER_DB_LOGIN = PUBLICATION_OVERRIDES.zeroServerDbLogin ?? CORE_ZERO_SERVER_DB_LOGIN;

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
  const publication = options?.publication ?? PUBLICATION_NAME;
  const zero_server_db_login = options?.zeroServerDbLogin ?? ZERO_SERVER_DB_LOGIN;
  const grants = new Map<string, Set<string>>();
  for (const {table, columns} of [...SERVER_READS, ...EXTRA_SERVER_READS, ...(options?.serverReads ?? [])]) {
    const names = grants.get(table) ?? new Set<string>();
    for (const column of columns) names.add(column);
    grants.set(table, names);
  }
  const server_reads = Array.from(grants, /** Preserve grant order. */ ([table, columns]) => ({table, columns: [...columns]}));
  return {publication, zero_server_db_login, server_reads, tables: publicationTables(tables)};
}
