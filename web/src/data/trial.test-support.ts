import { readRunEnding } from "@/lib/team-run";

import { importedRead, trialWireSchema, type fetchApiTrial } from "./client";

/** Build shared authorized detail; trials allow analysis unless overridden. */
export function trialDetail(
  trialId: string,
  overrides: Partial<Awaited<ReturnType<typeof fetchApiTrial>>> = {},
): Awaited<ReturnType<typeof fetchApiTrial>> {
  const { imported: wireImported, ...parsed } = trialWireSchema.parse({
      trial_id: trialId,
      task_id: null,
      agent_name: "codex",
      model_name: "gpt-5.4",
      exception_type: null,
      started_at: "2026-08-27T10:00:00Z",
      finished_at: "2026-08-27T10:01:00Z",
      cost_usd: null,
      can_analyze: true,
    });
  return {
    ...parsed,
    hasEmbeddedTrajectory: false,
    ending: readRunEnding(undefined),
    imported: importedRead(wireImported),
    ...overrides,
  };
}

/** A rewards read as the API answers it: the opted-in wrapper, else the plain array. */
export function rewardsRead(url: string, rows: unknown[]): Response | null {
  const [path, query] = url.split("?");
  if (!path.endsWith("/rewards")) return null;
  return Response.json(query === "include_declared_grading_type=true"
    ? { rewards: rows, declared_grading_type: null } : rows);
}
