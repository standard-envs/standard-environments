import {createBuilder, createSchema, defineQueries, defineQuery, json, string, table} from '@rocicorp/zero';

/** One stored document of the listed benchmark: the only table a signed-out client can read. */
export const publicBenchmarkParts = table('publicBenchmarkParts').from('public_benchmark_parts').columns({
  listingId: string().from('listing_id'), part: string(), digest: string(), content: json().from('value'),
}).primaryKey('listingId', 'part');
/** What a signed-out client connects with, which names no private table or column. */
export const publicSchema = createSchema({enableLegacyQueries: false, enableLegacyMutators: false, tables: [publicBenchmarkParts]});
const zql = createBuilder(publicSchema);

/** All a signed-out client can ask for: every listing's card, one listing's documents, and one chunk's runs or one measure's per-task part on demand. */
export const publicQueries = defineQueries({
  publicBenchmark: {
    cards: defineQuery(() => zql.publicBenchmarkParts.where('part', 'card')),
    // Review (PR 1529, load only the visible task chunks) does not hold: production's published
    // benchmarks hold 275 members in all, and a narrower query needs a measured slow page first
    // (Evidence rule 4); RandomBench's visitor cost is recorded in the plan.
    page: defineQuery(({args}: {args: {listing: string}}) =>
      zql.publicBenchmarkParts.where('listingId', args.listing).where('part', 'NOT LIKE', 'runs:%')
        .where('part', 'NOT LIKE', 'bytask:%')),
    runs: defineQuery(({args}: {args: {listing: string; chunk: number}}) =>
      zql.publicBenchmarkParts.where('listingId', args.listing).where('part', `runs:${args.chunk}`)),
    // See more's figures load only when it opens, so By task's parts wait for this query: it reads the unchunked
    // `bytask:<measure>` name and every chunk `bytask:<measure>:<n>`, `\`-escaping `\`, `_` and `%` in the measure.
    bytask: defineQuery(({args}: {args: {listing: string; measure: string}}) =>
      zql.publicBenchmarkParts.where('listingId', args.listing)
        .where(({or, cmp}) => or(
          cmp('part', '=', `bytask:${args.measure}`),
          cmp('part', 'LIKE', `bytask:${args.measure.replace(/[\\%_]/g, '\\$&')}:%`),
        ))),
  },
});
