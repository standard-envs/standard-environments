import { trialWireSchema, type fetchApiTrial } from "./client";

/** Build the authorized detail shared by transcript, association and retry queries. */
export function trialDetail(
  trialId: string,
  overrides: Partial<Awaited<ReturnType<typeof fetchApiTrial>>> = {},
): Awaited<ReturnType<typeof fetchApiTrial>> {
  return {
    ...trialWireSchema.parse({
      trial_id: trialId,
      task_id: null,
      agent_name: "codex",
      model_name: "gpt-5.4",
      exception_type: null,
      started_at: "2026-08-27T10:00:00Z",
      finished_at: "2026-08-27T10:01:00Z",
      cost_usd: null,
      can_analyze: true,
    }),
    hasEmbeddedTrajectory: false,
    ...overrides,
  };
}
