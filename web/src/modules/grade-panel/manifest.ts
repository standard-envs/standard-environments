import { z } from "zod";

import { defineModule } from "../types";

export const gradePanelConfigSchema = z.object({
  /** Ground-truth capture UI. Rendering is further gated on `can_review`. */
  showGroundTruth: z.boolean().default(false),
  showWeights: z.boolean().default(true),
  /** Collapse passing criteria so failures lead. */
  collapsePassing: z.boolean().default(true),
  /** Animate the headline score. Off in review queues where it just delays. */
  animateScore: z.boolean().default(true),
});

export type GradePanelConfig = z.infer<typeof gradePanelConfigSchema>;

export const gradePanelManifest = defineModule({
  id: "grade-panel",
  name: "Grades",
  description:
    "Per-criterion scores, weighted total, and failure reasons from reward-details.json, with optional ground-truth capture for the calibration loop.",
  version: "1.0.0",
  configSchema: gradePanelConfigSchema,
  // Two resources: reward-details.json carries only criterion ids and scores,
  // so the statements and weights have to come from the criteria set.
  requires: ["grade", "criteria"],
  writes: ["grade.setGroundTruth"],
  load: () => import("./module"),
});
