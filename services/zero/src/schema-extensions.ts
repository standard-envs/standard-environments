import type {CoreSchemaTables} from './schema.ts';

/** Private tables composed into the single Zero schema during a hosted build; empty in public core. */
export const extraTables = [] as const;

/** Build private Zero relationships against core tables during a hosted build; empty in public core. */
export function createExtraRelationships(_core: CoreSchemaTables) {
  return [] as const;
}
