import type { CorpusTask } from "@/data/dataset-client";

/** A writer may copy a published fork even without permission to run it. */
export function canForkTask(canWrite: boolean, visibility: CorpusTask["visibility"], canRun: boolean): boolean {
  return canWrite && (canRun || visibility === "public_fork");
}
