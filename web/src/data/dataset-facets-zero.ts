import type { ZeroBenchmarkFacetPair, ZeroDatasetFacetsSnapshot, ZeroDatasetPublication } from "@/lib/zero-reads";

import type { DatasetFacets, DatasetFilters } from "./dataset-client";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

type FacetAxis = "domain" | "capability";

const CHUNK_CHARACTERS = 100;
/** The characters Python's `str.split()` splits on, which `split_words` and the stored word sets use. */
const PYTHON_WHITESPACE = /[\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+/;

/** Lookup registry terms by key and label for one Library facet axis. */
function registryMaps(axis: FacetAxis): {
  labelToKey: Map<string, string>;
  keyToLabel: Map<string, string>;
} {
  const labelToKey = new Map<string, string>();
  const keyToLabel = new Map<string, string>();
  const entry = BUNDLED_TAXONOMY_REGISTRY.axes.find(/** Match the requested taxonomy axis. */ (item) => item.axis === axis);
  for (const term of entry?.terms ?? []) {
    labelToKey.set(term.label, term.key);
    keyToLabel.set(term.key, term.label);
  }
  return { labelToKey, keyToLabel };
}

const REGISTRY_BY_AXIS: Record<FacetAxis, ReturnType<typeof registryMaps>> = {
  domain: registryMaps("domain"),
  capability: registryMaps("capability"),
};

/** Normalize a scalar or array filter input into trimmed non-empty strings. */
function normalizeFilterValues(value: string | readonly string[] | undefined): string[] {
  if (value === undefined) return [];
  const list = typeof value === "string" ? [value] : value;
  const result: string[] = [];
  for (const item of list) {
    const trimmed = item.trim();
    if (trimmed) result.push(trimmed);
  }
  return result;
}

/** Classified Zero-eligibility mode for one Library `DatasetFilters` selection. */
export type DatasetFilterMode =
  | { readonly kind: "unfiltered" }
  | { readonly kind: "metadata"; readonly words: readonly string[] }
  | {
    readonly kind: "single_taxonomy";
    readonly words: readonly string[];
    readonly domainKey: string | null;
    readonly capabilityKey: string | null;
  }
  | { readonly kind: "rest_only" };

/** Classify Library filters into unfiltered, metadata-only, single-select taxonomy, or REST-only (`searchTasks` or multi-select). */
export function classifyDatasetFilters(filters: DatasetFilters = {}): DatasetFilterMode {
  const q = filters.q?.trim() ?? "";
  if (q && filters.searchTasks) return { kind: "rest_only" };
  const domains = controlledFilterKeys("domain", normalizeFilterValues(filters.domain));
  const capabilities = controlledFilterKeys("capability", [
    ...normalizeFilterValues(filters.capability),
    ...normalizeFilterValues(filters.category),
  ]);
  if (domains.length > 1 || capabilities.length > 1) return { kind: "rest_only" };
  const words = splitSearchWords(q);
  if (domains.length === 1 || capabilities.length === 1) {
    return {
      kind: "single_taxonomy",
      words,
      domainKey: domains[0] ?? null,
      capabilityKey: capabilities[0] ?? null,
    };
  }
  if (words.length > 0) return { kind: "metadata", words };
  return { kind: "unfiltered" };
}

/** Split *q* into deduplicated lowercase chunks matching `catalog_search.split_words`. */
export function splitSearchWords(q: string): string[] {
  const seen = new Set<string>();
  const words: string[] = [];
  for (const rawWord of q.toLowerCase().split(PYTHON_WHITESPACE)) {
    if (!rawWord) continue;
    const characters = Array.from(rawWord);
    for (let start = 0; start < characters.length; start += CHUNK_CHARACTERS) {
      const piece = characters.slice(start, start + CHUNK_CHARACTERS).join("");
      if (!seen.has(piece)) {
        seen.add(piece);
        words.push(piece);
      }
    }
  }
  return words;
}

/** Map selected registry labels on *axis* to keys, preserving unknown legacy values. */
export function controlledFilterKeys(axis: FacetAxis, values: readonly string[]): string[] {
  const { labelToKey } = REGISTRY_BY_AXIS[axis];
  const seen = new Set<string>();
  const keys: string[] = [];
  for (const raw of values) {
    const trimmed = raw.trim();
    if (!trimmed) continue;
    const key = labelToKey.get(trimmed) ?? trimmed;
    if (!seen.has(key)) {
      seen.add(key);
      keys.push(key);
    }
  }
  return keys;
}

/** The publications each search word's stored word-set read found, keyed by the word. */
export type SearchWordMatches = ReadonlyMap<string, ReadonlySet<string>>;

/** Check whether a replicated publication holds every keyword in name, org, description or its stored word set. */
export function metadataMatchesDataset(row: ZeroDatasetPublication, words: readonly string[], found?: SearchWordMatches): boolean {
  if (words.length === 0) return true;
  if (!row.dataset) return false;
  const name = row.name.toLowerCase();
  const org = row.dataset.org.toLowerCase();
  const description = (row.dataset.description ?? "").toLowerCase();
  return words.every(/** Match every keyword in the live metadata or the word set Zero matched. */ (word) =>
    name.includes(word) || org.includes(word) || description.includes(word) || Boolean(found?.get(word)?.has(row.datasetId)),
  );
}

/** Compare facet options by benchmark count DESC, then deterministic code-point label/key ASC. */
function compareFacetValues(
  left: DatasetFacets["domains"][number],
  right: DatasetFacets["domains"][number],
): number {
  const byCount = right.benchmark_count - left.benchmark_count;
  if (byCount !== 0) return byCount;
  // Deterministic code-point tie-break; mixed-case or non-ASCII labels can differ from Postgres locale collation.
  if (left.label < right.label) return -1;
  if (left.label > right.label) return 1;
  if (left.key < right.key) return -1;
  if (left.key > right.key) return 1;
  return 0;
}

/** Count distinct matching publications per term on *axis*, applying the opposite axis's selection. */
function countAxisFacets(
  axis: FacetAxis,
  pairs: readonly ZeroBenchmarkFacetPair[],
  allowedDatasetIds: ReadonlySet<string>,
  selectedOnAxis: readonly string[],
  selectedOnOther: ReadonlySet<string>,
): DatasetFacets["domains"] {
  const buckets = new Map<string, { key: string; label: string; datasets: Set<string> }>();
  for (const pair of pairs) {
    if (!allowedDatasetIds.has(pair.datasetId)) continue;
    const key = axis === "domain" ? pair.domainKey : pair.capabilityKey;
    const label = axis === "domain" ? pair.domainLabel : pair.capabilityLabel;
    const otherKey = axis === "domain" ? pair.capabilityKey : pair.domainKey;
    if (!key) continue;
    if (selectedOnOther.size > 0 && (!otherKey || !selectedOnOther.has(otherKey))) continue;
    const resolvedLabel = label ?? key;
    const bucketId = `${key}\0${resolvedLabel}`;
    let bucket = buckets.get(bucketId);
    if (!bucket) {
      bucket = { key, label: resolvedLabel, datasets: new Set() };
      buckets.set(bucketId, bucket);
    }
    bucket.datasets.add(pair.datasetId);
  }
  const items: DatasetFacets["domains"] = Array.from(
    buckets.values(),
    /** Convert one distinct-publication bucket into a facet option. */
    (bucket) => ({
      key: bucket.key,
      label: bucket.label,
      value: bucket.label,
      benchmark_count: bucket.datasets.size,
    }),
  ).sort(compareFacetValues);
  const present = new Set(items.map(/** Track keys already represented in the counted options. */ (item) => item.key));
  const { keyToLabel } = REGISTRY_BY_AXIS[axis];
  for (const wantedKey of selectedOnAxis) {
    const knownLabel = keyToLabel.get(wantedKey);
    if (knownLabel !== undefined && !present.has(wantedKey)) {
      items.push({ key: wantedKey, label: knownLabel, value: knownLabel, benchmark_count: 0 });
      present.add(wantedKey);
    }
  }
  return items;
}

/** Compute Library `DatasetFacets` from stored Zero facet summaries, or undefined when REST must answer. */
export function datasetFacetsFromZero(
  snapshot: ZeroDatasetFacetsSnapshot,
  filters: DatasetFilters = {},
  found?: SearchWordMatches,
): DatasetFacets | undefined {
  if (
    snapshot.taxonomyVersion !== BUNDLED_TAXONOMY_REGISTRY.version ||
    snapshot.summariesTaxonomyVersion !== BUNDLED_TAXONOMY_REGISTRY.version
  ) return undefined;
  if (
    !snapshot.viewerOnlyReady ||
    snapshot.hasStaleMarks ||
    snapshot.hasSummaryStaleMarks ||
    snapshot.hasViewerOnlyStaleMarks ||
    snapshot.hasMalformedSummaries ||
    snapshot.viewerOnlyMemberCount > 0
  ) {
    return undefined;
  }
  const words = splitSearchWords(filters.q ?? "");
  const allowedDatasetIds = new Set<string>();
  for (const publication of snapshot.publications) {
    if (!publication.dataset) return undefined;
    if (metadataMatchesDataset(publication, words, found)) {
      allowedDatasetIds.add(publication.datasetId);
    }
  }
  const selectedDomains = controlledFilterKeys("domain", normalizeFilterValues(filters.domain));
  const selectedCapabilities = controlledFilterKeys("capability", [
    ...normalizeFilterValues(filters.capability),
    ...normalizeFilterValues(filters.category),
  ]);
  const domains = countAxisFacets(
    "domain",
    snapshot.pairs,
    allowedDatasetIds,
    selectedDomains,
    new Set(selectedCapabilities),
  );
  const capabilities = countAxisFacets(
    "capability",
    snapshot.pairs,
    allowedDatasetIds,
    selectedCapabilities,
    new Set(selectedDomains),
  );
  return { domains, capabilities, categories: capabilities };
}
