import { z } from "zod";
import type { RunGroup } from "./run-groups-client";

/** A job's frozen settings that the job read exposes and a configuration keys on. */
export const frozenJobSchema = z.object({
  environment: z.string().nullable().optional(),
  model_quantization: z.string().nullable().optional(), judge_model_quantization: z.string().nullable().optional(),
  model_sampling: z.record(z.string(), z.union([z.number(), z.string()])).nullable().optional(),
  judge_model_sampling: z.record(z.string(), z.union([z.number(), z.string()])).nullable().optional(),
  model_load_settings: z.record(z.string(), z.union([z.string(), z.array(z.string())])).optional(),
  model_parallel_slots: z.number().int().nullable().optional(),
});
type Target = RunGroup["targets"][number];
/** The launch target's requested fields, by the name the key and the export use. */
// Review (PR 929): the credential route is left out on purpose. A configuration is what was
// evaluated; the route is how it was paid, and every row still exports it as `auth_route`.
// The recorded-field key before this PR left it out too.
export const TARGET_FIELDS: Record<string, (target: Target) => unknown> = {
  harness: (t) => t.harness, harness_version: (t) => t.harnessVersion, model: (t) => t.modelName, provider: (t) => t.modelProvider,
  reasoning_effort: (t) => t.reasoningEffort, judge_backend: (t) => t.judge?.backend, judge_model: (t) => t.judge?.model, judge_effort: (t) => t.judge?.effort,
};
/** Every field a requested target can carry, in export order: the target's, then the job's frozen settings. */
// The verifier mode is not one: it comes from the task (task_runtime), which task_digest already pins.
export const REQUESTED_FIELDS: readonly string[] = [...Object.keys(TARGET_FIELDS),
  ...Object.keys(frozenJobSchema.shape).map((key) => (key === "environment" ? "execution_lane" : key))];
