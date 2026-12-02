import type { ZeroDatasetPublication } from "@/lib/zero-reads";

import type { DatasetCollection, DatasetDetail, DatasetSummary } from "./dataset-client";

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
  // Code-point tie-break matches Zero's `.orderBy('name', 'asc')` deterministically;
  // mixed-case or non-ASCII names can differ from PostgreSQL's locale collation on REST.
  if (left.name < right.name) return -1;
  if (left.name > right.name) return 1;
  if (left.datasetId < right.datasetId) return -1;
  if (left.datasetId > right.datasetId) return 1;
  return 0;
}

/** Map one replicated canonical publication row to `DatasetSummary`; undefined if incomplete. */
export function datasetSummaryFromZero(row: ZeroDatasetPublication): DatasetSummary | undefined {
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
  const current = rows.filter(/** Exclude historical rows present in the client table from `datasets.get`. */ (row) => row.isCurrent);
  const ordered = [...current].sort(comparePublications);
  const items: DatasetSummary[] = [];
  for (const row of ordered) {
    const summary = datasetSummaryFromZero(row);
    if (!summary) return undefined;
    items.push(summary);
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
