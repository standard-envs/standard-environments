import type { FacetFilters } from "@/lib/leaderboard-facets";
import { appendFacetFilters, startLeaderboardRead, competitorSchema, workflowsSchema } from "./leaderboard-filters";
import { z } from "zod";
import { leaderboardUsageSchema } from "@/lib/leaderboard-usage";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { leaderboardConfigurationFromWire, leaderboardConfigurationWireSchema } from "./dataset-client";
import { pageSelection } from "../../../services/zero/src/queries";

export const evidenceSchema = z.array(z.object({
  task_id: z.string().uuid(), task_name: z.string(), trial_id: z.string().uuid(), job_id: z.string().uuid(),
  configuration_id: z.string().nullable().optional(), task_version: z.number().nullable().optional(),
  task_digest: z.string().default(""), group_id: z.string().uuid(), round_number: z.number(), score: z.number(), included: z.boolean(), completion_seconds: z.number().nullable().default(null),
}));

export const rowSchema = competitorSchema.extend({
  configuration_id: z.string(),
  configuration: leaderboardConfigurationWireSchema.transform(leaderboardConfigurationFromWire),
  rank: z.number().nullable(),
  mean_score: z.number().nullable(),
  completed_rounds: z.number(),
  covered_tasks: z.number(),
  task_count: z.number(),
  next_round_covered_tasks: z.number(),
  next_round_score: z.number().nullable().optional(),
  pass_at_k: z.record(z.string(), z.number()),
  unfinished: z.boolean().default(false),
  usage: leaderboardUsageSchema.nullable().default(null),
  original_configurations: z.array(z.record(z.string(), z.unknown())).default([]),
  evidence: evidenceSchema,
  evidence_count: z.number().int().nonnegative().optional(),
  evidence_part: z.string().min(1).optional(),
  evidence_digest: z.string().nullable().optional(),
  evidence_ref: z.object({page: pageSelection, pageId: z.string().uuid(), boardId: z.string().uuid(), readerBenchmarkId: z.string().uuid().optional()}).optional(),
});

export const partitionSchema = z.object({ partition_id: z.string(), label: z.string(), run_group_ids: z.array(z.string()), covered_tasks: z.number(), task_count: z.number(), eligible_trials: z.number() });
export const pageSchema = z.object({
  workflows: workflowsSchema,
  evidence_board_id: z.string().uuid().optional(),
  group_id: z.string().nullable().optional(), partition_id: z.string().nullable().optional(),
  partitions: z.array(partitionSchema).default([]), exclusions: z.record(z.string(), z.number()).default({}),
  items: z.array(rowSchema), total: z.number(), limit: z.number(), offset: z.number(),
  revision: z.string(),
  source_unavailable: z.boolean().default(false),
  ignore_task_versions: z.boolean().default(false),
  revisions: z.array(z.object({ digest: z.string(), task_count: z.number(), current: z.boolean() })),
  incomplete: z.array(rowSchema), unresolved_group_ids: z.array(z.string().uuid()),
  scores_updating: z.boolean().optional(), scores_stale: z.boolean().optional(),
  computed_at: z.string().nullable().optional(),
  // When the stored Analyze board beside these rows was calculated, rows scored live included; an older API names none.
  board_computed_at: z.string().nullable().optional(),
  // No stored page yet and its build is asked for; the page arrives over Zero or the `leaderboard:` subject.
  building: z.boolean().default(false),
});

/** A stored row has inline samples or a complete reference to their part. */
function hasEvidenceSource(row: {evidence?: unknown[]; evidence_count?: number; evidence_part?: string}) {
  return row.evidence !== undefined || (row.evidence_count !== undefined && row.evidence_part !== undefined);
}
/** A replicated row may name evidence parts instead of carrying their contents. */
export const storedEvidenceSchema = rowSchema.pick({evidence_count: true, evidence_part: true, evidence_digest: true})
  .extend({evidence: evidenceSchema.optional()}).refine(hasEvidenceSource)
  .transform(/** Hold no samples until a referenced evidence part arrives. */ row => ({...row, evidence: row.evidence ?? []}));
const storedRowSchema = rowSchema.omit({evidence: true}).and(storedEvidenceSchema);
export const storedPageSchema = pageSchema.extend({
  workflow_enriched: z.boolean().optional(), items: z.array(storedRowSchema), incomplete: z.array(storedRowSchema),
});

/** What a page shows while its build runs; the stored page replaces it when the build lands, with no reload. */
export const BUILDING_PAGE = "Building this leaderboard; it appears here when the build finishes.";

export type BenchmarkLeaderboardRow = z.infer<typeof rowSchema>;
export type BenchmarkLeaderboardPage = z.infer<typeof pageSchema>;

/** The group *page* is for: the one it names, or *asked*, since a benchmark's default group's page names none. */
export const pageGroupId = (page: { group_id?: string | null }, asked: string | null) => page.group_id ?? asked;

/** Read one page for the named revision and comparison, in the chosen column order. */
export async function fetchBenchmarkLeaderboard(benchmarkId: string, { revision, offset, signal, groupId, partitionId, sort, filters }: {
  revision: string | null; offset: number; signal?: AbortSignal; groupId?: string | null; partitionId?: string | null; sort?: readonly string[]; filters?: FacetFilters;
}) {
  const params = new URLSearchParams({ limit: "50", offset: String(offset) });
  appendFacetFilters(params, filters);
  if (revision) params.set("revision", revision);
  if (groupId) params.set("group_id", groupId);
  if (partitionId) params.set("partition_id", partitionId);
  if (sort?.length) params.set("sort", sort.join(","));
  const withStart = startLeaderboardRead();
  return withStart(pageSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard?${params}`, { signal })));
}

const taskSchema = z.object({ task_id: z.string().uuid(), task_digest: z.string(), task_name: z.string() });
const settingsSchema = z.object({
  version: z.string(), task_ids: z.array(z.string().uuid()).nullable(), archived: z.boolean(),
  tasks: z.array(taskSchema),
  source_group_id: z.string().uuid().nullable().default(null),
  source_unavailable: z.boolean().default(false),
  ignore_task_versions: z.boolean().default(false),
  run_groups: z.array(z.object({ group_id: z.string().uuid(), created_at: z.string(), task_count: z.number().optional(), version: z.string().nullable().optional(), tasks: z.array(taskSchema) })).default([]),
});
export type LeaderboardSettings = z.infer<typeof settingsSchema>;

/** Load selectable tasks and a token that detects concurrent membership changes. */
export async function fetchLeaderboardSettings(benchmarkId: string, signal?: AbortSignal, sourceGroupId?: string) {
  const params = sourceGroupId ? `?source_group_id=${encodeURIComponent(sourceGroupId)}` : "";
  return settingsSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard/settings${params}`, { signal }));
}

/** Save all-current or an explicit task subset without starting another run. */
export async function saveLeaderboardSettings(benchmarkId: string, settings: {
  version: string;
  taskIds: string[] | null;
  sourceGroupId: string | null;
  ignoreTaskVersions: boolean;
  sourceVersion: string | null;
}) {
  const { version, taskIds, sourceGroupId, ignoreTaskVersions, sourceVersion } = settings;
  return settingsSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard/settings`, {
    method: "PUT", body: JSON.stringify({ version, task_ids: taskIds, source_group_id: sourceGroupId, ignore_task_versions: ignoreTaskVersions, source_version: sourceVersion }),
  }));
}


const harnessModelsSchema = z.record(z.string(), z.record(z.string(), z.array(z.tuple([z.string(), z.string()]))));
/** A group's model lists, or the editor's model choices, by harness then version. */
export type HarnessModels = z.infer<typeof harnessModelsSchema>;

export const comparisonGroupSchema = z.object({
  group_id: z.string().uuid(), name: z.string(), legacy: z.boolean().default(false), unavailable: z.boolean().default(false),
  task_ids: z.array(z.string()), run_group_ids: z.array(z.string()).nullable(),
  task_version_from: z.number(), task_version_to: z.number(),
  harness_versions: z.record(z.string(), z.array(z.string())),
  // Harness, then version, then [provider, model] pairs; a version with no list counts every model.
  harness_models: harnessModelsSchema.optional(),
  task_versions: z.enum(["combine", "separate"]), harnesses: z.enum(["combine", "separate"]),
  harness_version_mode: z.enum(["combine", "separate"]),
  // Only a dataset's groups have these: who reads the group, its update token, and whether this viewer may change it.
  kind: z.enum(["public", "custom"]).optional(),
  version: z.string().optional(),
  editable: z.boolean().optional(),
});
/** A dataset group's audience: every signed-in user (public) or only its creator (custom). */
export type GroupKind = "public" | "custom";
export const groupsSchema = z.object({
  workflows: workflowsSchema,
  version: z.string(), archived: z.boolean(), groups: z.array(comparisonGroupSchema),
  tasks: z.array(z.object({ task_id: z.string(), task_name: z.string(), org: z.string(), versions: z.array(z.number()) })),
  run_groups: z.array(z.object({ group_id: z.string(), created_at: z.string(), eligible_trials: z.number() })),
  task_versions: z.array(z.number()), harness_versions: z.record(z.string(), z.array(z.string())),
  harness_models: harnessModelsSchema.optional(),
  // The group Analyze opens when none is chosen: the first with a ranked row this viewer may read.
  opens_group_id: z.string().uuid().nullish(),
});
export type ComparisonGroup = z.infer<typeof comparisonGroupSchema>;
export type LeaderboardGroups = z.infer<typeof groupsSchema>;

/** Read saved groups and visible allowed-value choices. */
export async function fetchLeaderboardGroups(benchmarkId: string, signal?: AbortSignal) {
  return groupsSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard/groups`, { signal }));
}

/** Read visible saved groups without loading editor choices. */
export async function fetchLeaderboardGroupsSummary(benchmarkId: string, signal?: AbortSignal) {
  return groupsSchema.pick({ archived: true, groups: true, opens_group_id: true, workflows: true }).parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard/groups/summary`, { signal }));
}

/** Replace saved groups against the editor's optimistic token. */
export async function saveLeaderboardGroups(benchmarkId: string, version: string, groups: ComparisonGroup[]) {
  return groupsSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard/groups`, { method: "PUT", body: JSON.stringify({ version, groups }) }));
}

/** Preview independent comparisons and the reasons evidence is excluded. */
export async function previewLeaderboardGroup(benchmarkId: string, group: ComparisonGroup) {
  return pageSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard/groups/preview`, { method: "POST", body: JSON.stringify(group) }));
}
