import { z } from "zod";

import { defineModule } from "../types";

export const failureModesConfigSchema = z.object({
  /** The criterion × agent matrix. The discriminator made visible (§8.4d). */
  showMatrix: z.boolean().default(true),
  /** The three-bucket taxonomy legend, for readers meeting it for the first time. */
  showTaxonomy: z.boolean().default(true),
  /** Signals the analyzer owes. Hiding them hides that the surface is partial. */
  showPending: z.boolean().default(true),
});

export type FailureModesConfig = z.infer<typeof failureModesConfigSchema>;

export const failureModesManifest = defineModule({
  id: "failure-modes",
  name: "Failure modes",
  description:
    "Attributes failure to the task, the agent, or the harness using cross-model agreement, and marks which findings are derived from artifacts versus owed by the analyzer (SPEC §8.4d, D18).",
  version: "1.0.0",
  configSchema: failureModesConfigSchema,
  // Deliberately NOT `verifier`: this instrument's whole premise is that one
  // trial cannot separate a weak model from a broken task. Requiring the
  // task-wide spread makes that structural rather than a convention.
  requires: ["taskTrials", "gateEvidence"],
  writes: [],
  load: () => import("./module"),
});
