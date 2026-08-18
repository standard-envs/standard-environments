import { z } from "zod";

import { defineModule } from "../types";

export const hintLadderConfigSchema = z.object({
  /** Rung-at-first-pass and L2 cross-agent variance (SPEC §8.4e). */
  showScalars: z.boolean().default(true),
  /** Per-rung run detail — which agent scored what. */
  showRuns: z.boolean().default(true),
  /** The §8.4f note that diagnostics are stored and sellable. */
  showProvenance: z.boolean().default(true),
});

export type HintLadderConfig = z.infer<typeof hintLadderConfigSchema>;

export const hintLadderManifest = defineModule({
  id: "hint-ladder",
  name: "Hint ladder",
  description:
    "Oracle + L0–L3 difficulty calibration: score per rung, the curve's classified shape, rung-at-first-pass and cross-agent variance at L2 (SPEC §8.4e, D19).",
  version: "1.0.0",
  configSchema: hintLadderConfigSchema,
  requires: ["taskTrials", "gateEvidence"],
  writes: [],
  load: () => import("./module"),
});
