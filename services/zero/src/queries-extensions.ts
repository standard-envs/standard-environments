import type {CoreQueryHelpers, ValidatedQueryNamespaces} from './queries.ts';

/** Build private Zero query namespaces with bound Zod validators; empty in public core. */
export function createExtraQueries(_helpers: CoreQueryHelpers) {
  return {} as const satisfies ValidatedQueryNamespaces;
}
