import { z } from "zod";

import { defineModule } from "../types";

export const forkComparisonManifest = defineModule({
  id: "fork-comparison",
  name: "Parent vs fork comparison",
  description: "Bundle and diagnostic evidence for an exact fork and its parent.",
  version: "1.0.0",
  configSchema: z.object({}),
  requires: ["forkComparison"],
  writes: ["draft.runGate", "ui.openDraft"],
  load: () => import("./module"),
});
