import { z } from "zod";

import { defineModule } from "../types";

export const criteriaListConfigSchema = z.object({
  /** Group by rewardkit subdirectory (= named reward dimension). */
  groupByDimension: z.boolean().default(true),
  showWeights: z.boolean().default(true),
  /** Show the `tests/…` path each criterion is read from. */
  showPaths: z.boolean().default(true),
  defaultExpanded: z.boolean().default(false),
  /** Kinds to render. Omitting one hides it — used by review surfaces that
   *  only care about judge rubrics. */
  kinds: z
    .array(z.enum(["programmatic", "judge"]))
    .min(1)
    .default(["programmatic", "judge"]),
});

export type CriteriaListConfig = z.infer<typeof criteriaListConfigSchema>;

export const criteriaListManifest = defineModule({
  id: "criteria-list",
  name: "Criteria",
  description:
    "Renders the bundle's rewardkit tests/ tree: .py criteria and .toml judge rubrics, grouped by reward dimension, with per-criterion detail.",
  version: "1.0.0",
  configSchema: criteriaListConfigSchema,
  requires: ["criteria"],
  writes: [
    "criteria.setWeight",
    "criteria.setStatement",
    "criteria.remove",
    "ui.openCriterion",
  ],
  load: () => import("./module"),
});
