import type postgres from 'postgres';
import type {PermissionsReader} from './handler.ts';

/** Read each list by primary key from the upstream database, where the API's triggers keep it current. */
export function permissionsReader(sql: postgres.Sql): PermissionsReader {
  return async userId => {
    const rows = await sql<{permissions: string[]}[]>`SELECT permissions FROM public.users WHERE user_id = ${userId}`;
    return rows[0]?.permissions ?? [];
  };
}
