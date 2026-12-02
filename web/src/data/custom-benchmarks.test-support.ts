import type { ZeroCustomBenchmark } from "@/lib/zero-reads";

import { BUNDLED_TAXONOMY_REGISTRY } from "./taxonomy-registry";
import type { CustomBenchmark, TaxonomyRegistry } from "./custom-benchmarks-client";

export const TEST_TAXONOMY: TaxonomyRegistry = {
  version: "v1",
  axes: [
    {
      axis: "domain",
      maxSelections: 3,
      requiresPrimary: true,
      terms: [
        { key: "software_computing", label: "Software & Computing", definition: "Software systems and computing." },
        { key: "finance", label: "Finance", definition: "Money, markets and accounting." },
      ],
    },
    {
      axis: "capability",
      maxSelections: 5,
      requiresPrimary: true,
      terms: [{ key: "coding_software_maintenance", label: "Software maintenance", definition: "Create, modify, debug, test, or review software." }],
    },
    { axis: "environment", maxSelections: 3, requiresPrimary: false, terms: [] },
  ],
};

/** The taxonomy route's body as ge-core's BENCHMARK_TAXONOMY_REGISTRY serves it; a Python test keeps the file equal to the route. */
export const BENCHMARK_TAXONOMY: TaxonomyRegistry = BUNDLED_TAXONOMY_REGISTRY;

/** Every capability that registry serves, in its order. */
export const WIDE_CAPABILITIES = BENCHMARK_TAXONOMY.axes.flatMap((axis) =>
  axis.axis === "capability" ? axis.terms : [],
);

/** A custom benchmark as the client reads it, with any field overridden. */
export function customBenchmark(overrides: Partial<CustomBenchmark> = {}): CustomBenchmark {
  return {
    benchmarkId: "5d0c1e2f-0000-4000-8000-00000000c0de",
    ownerId: "dev-contributor",
    name: "Tuning set",
    description: "",
    visibility: "private",
    domainKeys: ["software_computing"],
    capabilityKeys: ["coding_software_maintenance"],
    environmentKeys: [],
    taxonomyVersion: "v1",
    tags: [],
    taskCount: 3,
    archivedAt: null,
    createdAt: "2026-09-30T12:00:00Z",
    updatedAt: "2026-09-30T12:00:00Z",
    ...overrides,
  };
}

/** A replicated Zero custom benchmark header row with any field overridden. */
export function zeroCustomBenchmark(overrides: Partial<ZeroCustomBenchmark> = {}): ZeroCustomBenchmark {
  const ownerId = overrides.ownerId ?? "dev-contributor";
  return {
    benchmarkId: "5d0c1e2f-0000-4000-8000-00000000c0de",
    ownerId,
    name: "Zero Name",
    description: "",
    visibility: "private",
    publishedAt: null,
    domainKeys: ["software_computing"],
    capabilityKeys: ["coding_software_maintenance"],
    environmentKeys: [],
    taxonomyVersion: "v1",
    tags: [],
    approvedTaskCount: 1,
    hasPrompts: false,
    unapprovedCounts: [],
    deletionStartedAt: null,
    archivedAt: null,
    updatedAt: 2000,
    createdAt: 1000,
    viewerShare: [],
    publicListing: null,
    behindForks: { ownerId, hasUpdates: false },
    ...overrides,
  };
}
