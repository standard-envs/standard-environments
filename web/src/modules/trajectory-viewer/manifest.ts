import { z } from "zod";

import { defineModule } from "../types";

export const trajectoryViewerConfigSchema = z.object({
  /**
   * Show `system`/`user` steps.
   *
   * Off by default on SPEC §8.4i's instruction: the codex
   * `<recommended_plugins>` preamble "is long and uninteresting". The real
   * one in our corpus is a 6 KB skills manifest that would otherwise be the
   * first thing anyone sees.
   */
  showScene: z.boolean().default(false),
  /** The run-shape strip. The whole point of the surface; off only for embeds. */
  showMinimap: z.boolean().default(true),
  /** Tool results expanded on load. Off for review queues. */
  expandResults: z.boolean().default(false),
  /** Running cost meter (§8.4i: "a viewer spending their own credential… deserves to see the meter"). */
  showCost: z.boolean().default(true),
  density: z.enum(["comfortable", "dense"]).default("comfortable"),
  /** Characters of a tool result shown before it collapses behind a toggle. */
  resultClamp: z.number().int().min(120).max(20_000).default(900),
});

export type TrajectoryViewerConfig = z.infer<typeof trajectoryViewerConfigSchema>;

export const trajectoryViewerManifest = defineModule({
  id: "trajectory-viewer",
  name: "Trajectory",
  description:
    "ATIF-v1.7 trajectory for one trial: steps, tool calls, arguments, results, timing and running cost — with the run's shape (loops, stalls, failures) shown as a strip. Read-only by construction.",
  version: "1.0.0",
  configSchema: trajectoryViewerConfigSchema,
  requires: ["trajectory"],
  writes: [],
  load: () => import("./module"),
});
