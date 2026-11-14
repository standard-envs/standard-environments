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

/** Four capabilities, enough to show a list is not cut to its first one or first three. */
export const WIDE_CAPABILITIES = [
  { key: "coding_software_maintenance", label: "Software maintenance", definition: "Create, modify, debug, test, or review software." },
  { key: "data_analysis_modeling", label: "Data Analysis & Modeling", definition: "Analyze or model structured data." },
  { key: "research_information_retrieval", label: "Research & Information Retrieval", definition: "Find and synthesize information." },
  { key: "memory_context_management", label: "Memory & Context Management", definition: "Retain information across interactions." },
] as const;

/** TEST_TAXONOMY as the benchmark registry serves it: with Multiple, and a capability cap of all its capabilities. */
export const BENCHMARK_TAXONOMY: TaxonomyRegistry = {
  ...TEST_TAXONOMY,
  axes: TEST_TAXONOMY.axes.map((axis) =>
    axis.axis === "domain"
      ? { ...axis, terms: [...axis.terms, { key: "multiple", label: "Multiple", definition: "Spans more domains than three." }] }
      : axis.axis === "capability"
        ? { ...axis, maxSelections: WIDE_CAPABILITIES.length, terms: WIDE_CAPABILITIES }
        : axis,
  ),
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
