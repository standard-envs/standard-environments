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

/** All 16 capabilities ge-core's BENCHMARK_TAXONOMY_REGISTRY serves, in its order. */
export const WIDE_CAPABILITIES = [
  { key: "knowledge_question_answering", label: "Knowledge & Question Answering", definition: "Recall or apply knowledge to answer questions accurately." },
  { key: "research_information_retrieval", label: "Research & Information Retrieval", definition: "Find, select, and synthesize information from available sources." },
  { key: "analysis_reasoning", label: "Analysis & Reasoning", definition: "Infer, compare, diagnose, or solve through multi-step reasoning." },
  { key: "planning_optimization", label: "Planning & Optimization", definition: "Construct plans, schedules, routes, or resource-optimal decisions." },
  { key: "data_analysis_modeling", label: "Data Analysis & Modeling", definition: "Transform, analyze, visualize, or model structured and numeric data." },
  { key: "coding_software_maintenance", label: "Coding & Software Maintenance", definition: "Create, modify, debug, test, or review software artifacts." },
  { key: "scientific_experimentation", label: "Scientific Experimentation", definition: "Design, execute, or interpret experiments and scientific procedures." },
  { key: "perception_multimodal_understanding", label: "Perception & Multimodal Understanding", definition: "Interpret images, audio, video, diagrams, or mixed-modal evidence." },
  { key: "memory_context_management", label: "Memory & Context Management", definition: "Retain, retrieve, and organize information across extended interactions." },
  { key: "tool_api_use", label: "Tool & API Use", definition: "Select and invoke tools or programmatic interfaces correctly." },
  { key: "computer_gui_use", label: "Computer & GUI Use", definition: "Operate visual computer interfaces through user-level interactions." },
  { key: "workflow_execution", label: "Workflow Execution", definition: "Complete a multi-step operational process with stateful dependencies." },
  { key: "content_transformation", label: "Content Transformation", definition: "Translate, summarize, extract, rewrite, or reformat supplied content." },
  { key: "communication_support", label: "Communication & Support", definition: "Conduct conversations or produce audience-appropriate guidance and support." },
  { key: "games_simulation", label: "Games & Simulation", definition: "Act strategically within games, simulations, or rule-bound worlds." },
  { key: "safety_robustness", label: "Safety & Robustness", definition: "Resist harmful, deceptive, adversarial, or distribution-shifted conditions." },
] as const;

/** TEST_TAXONOMY as the benchmark registry serves it: with Multiple, and a capability cap of all its capabilities. */
export const BENCHMARK_TAXONOMY: TaxonomyRegistry = {
  ...TEST_TAXONOMY,
  axes: TEST_TAXONOMY.axes.map((axis) => {
    if (axis.axis === "domain") {
      return { ...axis, terms: [...axis.terms, { key: "multiple", label: "Multiple", definition: "Spans more domains than three." }] };
    } else if (axis.axis === "capability") {
      return { ...axis, maxSelections: WIDE_CAPABILITIES.length, terms: WIDE_CAPABILITIES };
    }
    return axis;
  }),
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
