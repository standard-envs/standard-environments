import {json, string, table} from '@rocicorp/zero';

/** One stored document of the listed benchmark: the only table a signed-out client can read. */
export const publicBenchmarkParts = table('publicBenchmarkParts').from('public_benchmark_parts').columns({
  listingId: string().from('listing_id'), part: string(), digest: string(), content: json().from('value'),
}).primaryKey('listingId', 'part');
