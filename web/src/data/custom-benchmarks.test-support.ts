import type { CustomBenchmark, TaxonomyRegistry } from "./custom-benchmarks-client";

export const TEST_TAXONOMY: TaxonomyRegistry = {
  version: "v1",
  axes: [
    {
      axis: "domain",
      maxSelections: 3,
      requiresPrimary: true,
      terms: [
        { key: "software_computing", label: "Software & Computing" },
        { key: "finance", label: "Finance" },
      ],
    },
    {
      axis: "capability",
      maxSelections: 5,
      requiresPrimary: true,
      terms: [{ key: "coding_software_maintenance", label: "Software maintenance" }],
    },
    { axis: "environment", maxSelections: 3, requiresPrimary: false, terms: [] },
  ],
};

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
