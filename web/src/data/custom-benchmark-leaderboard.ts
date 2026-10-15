import { z } from "zod";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { leaderboardConfigurationFromWire, leaderboardConfigurationWireSchema } from "./dataset-client";

const rowSchema = z.object({
  configuration_id: z.string(),
  configuration: leaderboardConfigurationWireSchema.transform(leaderboardConfigurationFromWire),
  rank: z.number().nullable(),
  mean_score: z.number().nullable(),
  completed_rounds: z.number(),
  covered_tasks: z.number(),
  task_count: z.number(),
  next_round_covered_tasks: z.number(),
  pass_at_k: z.record(z.string(), z.number()),
  evidence: z.array(z.object({
    task_id: z.string().uuid(), task_name: z.string(), trial_id: z.string().uuid(), job_id: z.string().uuid(),
    task_digest: z.string().default(""), group_id: z.string().uuid(), round_number: z.number(), score: z.number(), included: z.boolean(),
  })),
});

const pageSchema = z.object({
  items: z.array(rowSchema), total: z.number(), limit: z.number(), offset: z.number(),
  revision: z.string(),
  source_unavailable: z.boolean().default(false),
  ignore_task_versions: z.boolean().default(false),
  revisions: z.array(z.object({ digest: z.string(), task_count: z.number(), current: z.boolean() })),
  incomplete: z.array(rowSchema), unresolved_group_ids: z.array(z.string().uuid()),
});

export type BenchmarkLeaderboardRow = z.infer<typeof rowSchema>;

/** Read one page within an exact benchmark revision. */
export async function fetchBenchmarkLeaderboard(benchmarkId: string, revision: string | null, offset: number, signal?: AbortSignal) {
  const params = new URLSearchParams({ limit: "50", offset: String(offset) });
  if (revision) params.set("revision", revision);
  return pageSchema.parse(await fetchCustomBenchmarkJson(`/custom-benchmarks/${benchmarkId}/leaderboard?${params}`, { signal }));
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
