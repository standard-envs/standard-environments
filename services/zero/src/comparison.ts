import {z} from 'zod';

/** A bounded comparison viewport whose defaults resolve without a REST settings read. */
export const comparisonArgs = z.object({
  benchmarkId: z.uuid(), groupId: z.uuid().nullable().default(null),
  partitionId: z.string().max(256).nullable().default(null),
  revision: z.string().max(256).nullable().default(null),
  offset: z.number().int().min(0).max(10000).default(0),
  candidateIds: z.array(z.string().min(1).max(256)).max(8).nullable().default(null),
});
export type ComparisonArgs = z.input<typeof comparisonArgs>;

/** Keep Python and Zero authorization bound to the same route and selection identity. */
export function comparisonRequestKey(input: ComparisonArgs): string {
  const args = comparisonArgs.parse(input);
  return JSON.stringify([args.benchmarkId.toLowerCase(), args.groupId?.toLowerCase() ?? null, args.partitionId, args.revision, args.offset,
    args.candidateIds === null ? null : [...new Set(args.candidateIds)].sort()]);
}

/** Existing snake_case API DTOs remain unchanged inside the versioned display envelope. */
export interface ComparisonDocument {
  version: 1;
  benchmark: unknown;
  groups: unknown;
  page: unknown;
  metrics: Record<string, unknown>;
}
