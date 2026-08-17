import { z } from "zod";

import { defineModule } from "../types";

export const transcriptViewerConfigSchema = z.object({
  showTimings: z.boolean().default(true),
  showTokens: z.boolean().default(false),
  /** Hide `think` steps — reviewers triaging throughput usually want this. */
  showThinking: z.boolean().default(true),
  /** Expand tool payloads by default. Off for dense review queues. */
  expandPayloads: z.boolean().default(false),
  density: z.enum(["comfortable", "dense"]).default("comfortable"),
});

export type TranscriptViewerConfig = z.infer<typeof transcriptViewerConfigSchema>;

export const transcriptViewerManifest = defineModule({
  id: "transcript-viewer",
  name: "Transcript",
  description:
    "Agent steps, tool calls, and timings for one trial. Read-only by construction — it declares no writes at all.",
  version: "1.0.0",
  configSchema: transcriptViewerConfigSchema,
  requires: ["transcript"],
  writes: [],
  load: () => import("./module"),
});
