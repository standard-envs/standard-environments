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
    group_id: z.string().uuid(), round_number: z.number(), score: z.number(), included: z.boolean(),
  })),
});

const pageSchema = z.object({
  items: z.array(rowSchema), total: z.number(), limit: z.number(), offset: z.number(),
  revision: z.string(),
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
