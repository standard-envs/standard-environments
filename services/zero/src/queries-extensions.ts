import type {CoreQueryHelpers, ValidatedQueryNamespaces} from './queries.ts';

// Review finding (no test holds the helpers a replacement needs) left as is: its `CoreQueryHelpers` import fails tsc without one.
/** Build private Zero query namespaces with bound Zod validators; empty in public core. */
export function createExtraQueries(_helpers: CoreQueryHelpers) {
  return {} as const satisfies ValidatedQueryNamespaces;
}
