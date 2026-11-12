import { z } from "zod";

import { defineModule } from "../types";

export const verifierPanelConfigSchema = z.object({
  /** The nop/oracle ladder. Off where the gate is shown elsewhere on screen. */
  showGate: z.boolean().default(true),
  /** Collapse passing criteria so failures lead. */
  collapsePassing: z.boolean().default(true),
  /** Judge reasoning per criterion — the actionable half of a failure. */
  showReasoning: z.boolean().default(true),
  /** Weights and the recomputed-vs-reported check. */
  showWeights: z.boolean().default(true),
});

export type VerifierPanelConfig = z.infer<typeof verifierPanelConfigSchema>;

export const verifierPanelManifest = defineModule({
  id: "verifier-panel",
  name: "Verifier",
  description:
    "Per-criterion outcomes from reward-details.json with judge reasoning, the reward dimensions, and the validity gate's nop/oracle rungs as a ladder.",
  version: "1.0.0",
  configSchema: verifierPanelConfigSchema,
  // Two resources, two scopes: the verdict is this trial's, the gate is the
  // task's. A panel that showed one as the other would be the exact confusion
  // SPEC §8.4b's R9 exists to prevent.
  requires: ["verifier", "validityGate"],
  // One write: queueing the nop->oracle ladder when it has never run
  // (principal, 2026-08-26: gate probes are first-run options, and rerunning
  // a recorded gate is pointless — the button yields to results).
  writes: ["task.runGate"],
  load: () => import("./module"),
});
