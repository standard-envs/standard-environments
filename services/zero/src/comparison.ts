import {z} from 'zod';

/** A bounded comparison viewport whose defaults resolve without a REST settings read. */
export const comparisonArgs = z.object({
  benchmarkId: z.uuid(), groupId: z.uuid().nullable().default(null),
  partitionId: z.string().max(256).nullable().default(null),
  revision: z.string().max(256).nullable().default(null),
  offset: z.number().int().min(0).max(10000).default(0),
  candidateIds: z.array(z.string().min(1).max(256)).max(8).nullable().default(null),
  // Leaderboard order, first key first; absent when unsorted, so older APIs accept the forwarded args.
  sort: z.array(z.string().regex(/^[a-z_]+(@[1-9][0-9]*)?:(asc|desc)$/)).optional(),
}).strict().refine(args => new TextEncoder().encode(selectionKey(args)).byteLength <= 2048,
  'Comparison selection key must be at most 2048 UTF-8 bytes');
export type ComparisonArgs = z.input<typeof comparisonArgs>;

/** Keep Python and Zero authorization bound to the same route and selection identity. */
export function comparisonRequestKey(input: ComparisonArgs): string {
  const args = comparisonArgs.parse(input);
  return selectionKey(args);
}

/** Serialize validated selections before enforcing the database index's byte budget; a sort is
appended only when chosen, so every unsorted key stays as it was stored. */
function selectionKey(args: {benchmarkId: string; groupId: string | null; partitionId: string | null;
  revision: string | null; offset: number; candidateIds: string[] | null; sort?: string[]}): string {
  const key: unknown[] = [args.benchmarkId.toLowerCase(), args.groupId?.toLowerCase() ?? null, args.partitionId, args.revision, args.offset,
    args.candidateIds === null ? null : [...new Set(args.candidateIds)].sort()];
  return JSON.stringify(args.sort?.length ? [...key, args.sort] : key);
}
