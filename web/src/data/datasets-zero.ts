import type { ZeroDatasetFacetCountsSnapshot, ZeroDatasetPublication } from "@/lib/zero-reads";

import type { DatasetCollection, DatasetDetail, DatasetSummary } from "./dataset-client";
import { type DatasetFilterMode, metadataMatchesDataset, type SearchWordMatches } from "./dataset-facets-zero";
import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";

/** Convert an optional epoch-ms timestamp to ISO-8601; returns undefined on invalid input. */
function isoFromZero(value: number | null | undefined): string | null | undefined {
  if (value === null || value === undefined) return null;
  if (!Number.isFinite(value)) return undefined;
  const date = new Date(value);
  return Number.isFinite(date.valueOf()) ? date.toISOString() : undefined;
}

/** True when an optional epoch-ms timestamp is present. */
function hasTimestamp(value: number | null | undefined): value is number {
  return value !== null && value !== undefined;
}

/** Order publications by count DESC, date DESC NULLS LAST, and code-point name/id ASC. */
function comparePublications(left: ZeroDatasetPublication, right: ZeroDatasetPublication): number {
  const byCount = right.signedInScoredRunCount - left.signedInScoredRunCount;
  if (byCount !== 0) return byCount;
  const leftDate = left.sourcePublishedAt;
  const rightDate = right.sourcePublishedAt;
  if (hasTimestamp(leftDate) && hasTimestamp(rightDate)) {
    if (rightDate !== leftDate) return rightDate - leftDate;
  } else if (hasTimestamp(leftDate)) {
    return -1;
  } else if (hasTimestamp(rightDate)) {
    return 1;
  }
  // Deterministic code-point tie-break across browser locales; mixed-case or
  // non-ASCII names can differ from PostgreSQL's locale collation on REST.
  if (left.name < right.name) return -1;
  if (left.name > right.name) return 1;
  if (left.datasetId < right.datasetId) return -1;
  if (left.datasetId > right.datasetId) return 1;
  return 0;
}

/** Map one replicated canonical publication row to `DatasetSummary`; undefined if incomplete. */
function datasetSummaryFromZero(row: ZeroDatasetPublication): DatasetSummary | undefined {
  if (!row.dataset) return undefined;
  if (!Number.isFinite(row.signedInScoredRunCount) || row.signedInScoredRunCount < 0) return undefined;
  if (!Number.isFinite(row.dataset.taskCount) || row.dataset.taskCount < 0) return undefined;
  const sourcePublishedAt = isoFromZero(row.sourcePublishedAt);
  if (sourcePublishedAt === undefined) return undefined;
  return {
    id: row.datasetId,
    org: row.dataset.org,
    name: row.name,
    version: row.version,
    taskCount: row.dataset.taskCount,
    scoredRunCount: row.signedInScoredRunCount,
    matchingTaskCount: null,
    licenseExpression: row.licenseExpression,
    sourceRevision: row.sourceRevisionValue,
    description: row.dataset.description ?? null,
    sourcePublishedAt,
    derived: false,
  };
}

/** Map replicated current publications into the REST-ordered `DatasetCollection`, or undefined if incomplete. */
export function datasetCollectionFromZero(
  rows: readonly ZeroDatasetPublication[],
): DatasetCollection | undefined {
  const ordered = [...rows].sort(comparePublications);
  const items: DatasetSummary[] = [];
  for (const row of ordered) {
    const summary = datasetSummaryFromZero(row);
    if (!summary) return undefined;
    items.push(summary);
  }
  return { items, total: items.length };
}

/** Filter replicated current publications by keywords in metadata or stored word sets, in REST order; undefined if a row is incomplete. */
export function datasetCollectionFromZeroMetadata(
  rows: readonly ZeroDatasetPublication[],
  words: readonly string[],
  found?: SearchWordMatches,
): DatasetCollection | undefined {
  const ordered = [...rows].sort(comparePublications);
  const items: DatasetSummary[] = [];
  for (const row of ordered) {
    const summary = datasetSummaryFromZero(row);
    if (!summary) return undefined;
    if (metadataMatchesDataset(row, words, found)) {
      items.push(summary);
    }
  }
  return { items, total: items.length };
}

/** Filter current publications by single-select taxonomy counts and optional keywords, or undefined for REST fallback. */
export function datasetCollectionFromZeroTaxonomy(
  snapshot: ZeroDatasetFacetCountsSnapshot,
  mode: Extract<DatasetFilterMode, { kind: "single_taxonomy" }>,
  found?: SearchWordMatches,
): DatasetCollection | undefined {
  if (snapshot.countsTaxonomyVersion !== BUNDLED_TAXONOMY_REGISTRY.version) return undefined;
  if (
    !snapshot.viewerOnlyReady ||
    snapshot.hasStaleMarks ||
    snapshot.hasCountStaleMarks ||
    snapshot.hasViewerOnlyStaleMarks ||
    snapshot.viewerOnlyMemberCount > 0
  ) return undefined;
  const countsByDataset = new Map<string, number>();
  for (const row of snapshot.counts) {
    if ((row.domainKey ?? null) !== mode.domainKey || (row.capabilityKey ?? null) !== mode.capabilityKey) {
      continue;
    }
    if (!Number.isFinite(row.taskCount) || row.taskCount < 0) return undefined;
    countsByDataset.set(row.datasetId, row.taskCount);
  }
  const ordered = [...snapshot.publications].sort(comparePublications);
  const items: DatasetSummary[] = [];
  for (const row of ordered) {
    const summary = datasetSummaryFromZero(row);
    if (!summary) return undefined;
    const matched = countsByDataset.get(row.datasetId) ?? 0;
    if (matched > 0 && metadataMatchesDataset(row, mode.words, found)) {
      items.push({ ...summary, matchingTaskCount: matched });
    }
  }
  return { items, total: items.length };
}

/** Map one replicated canonical publication row to `DatasetDetail`; undefined if incomplete. */
export function datasetDetailFromZero(row: ZeroDatasetPublication): DatasetDetail | undefined {
  const summary = datasetSummaryFromZero(row);
  if (!summary) return undefined;
  const createdAt = isoFromZero(row.createdAt);
  if (!createdAt) return undefined;
  return {
    ...summary,
    provenance: {
      sourceUpstream: row.sourceUpstream,
      sourceRevisionKind: row.sourceRevisionKind,
      sourceRevisionValue: row.sourceRevisionValue,
      sourceDigest: row.sourceDigest ?? null,
      converterName: row.converterName,
      converterVersion: row.converterVersion,
      harborVersion: row.harborVersion,
      licenseExpression: row.licenseExpression,
      licenseSource: row.licenseSource ?? null,
      notices: Array.isArray(row.notices) ? [...row.notices] : [],
      createdAt,
    },
  };
}
