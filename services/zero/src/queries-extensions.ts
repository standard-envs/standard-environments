import type {z} from 'zod';
import type {CoreQueryHelpers} from './queries.ts';

/** Private query argument validators composed into `KEYED_QUERIES`; empty in public core. */
export const EXTRA_KEYED_QUERIES: Record<string, z.ZodType> = {};

/** Build private Zero query namespaces against core helpers; empty in public core. */
export function createExtraQueries(_helpers: CoreQueryHelpers) {
  return {} as const;
}
