import {createBuilder, createSchema, defineQueries, defineQuery, json, string, table} from '@rocicorp/zero';

/** One stored document of the listed benchmark: the only table a signed-out client can read. */
export const publicBenchmarkParts = table('publicBenchmarkParts').from('public_benchmark_parts').columns({
  listingId: string().from('listing_id'), part: string(), digest: string(), content: json().from('value'),
}).primaryKey('listingId', 'part');
/** What a signed-out client connects with, which names no private table or column. */
export const publicSchema = createSchema({enableLegacyQueries: false, enableLegacyMutators: false, tables: [publicBenchmarkParts]});
const zql = createBuilder(publicSchema);

/** All a signed-out client can ask for: every listing's card, one listing's documents, and one chunk's runs on demand. */
export const publicQueries = defineQueries({
  publicBenchmark: {
    cards: defineQuery(() => zql.publicBenchmarkParts.where('part', 'card')),
    page: defineQuery(({args}: {args: {listing: string}}) =>
      zql.publicBenchmarkParts.where('listingId', args.listing).where('part', 'NOT LIKE', 'runs:%')),
    runs: defineQuery(({args}: {args: {listing: string; chunk: number}}) =>
      zql.publicBenchmarkParts.where('listingId', args.listing).where('part', `runs:${args.chunk}`)),
  },
});
