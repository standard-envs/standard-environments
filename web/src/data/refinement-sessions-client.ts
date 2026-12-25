import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

import { datasetJson } from "./dataset-client";
import { fetchZip } from "./traces-client";

const refinementSessionsSchema = z.object({
  collecting: z.boolean(),
  // Null until collecting was first turned on.
  workflow_id: z.string().nullable(),
});

/** Whether the sessions of refinement jobs are collected, and the id their runs are read under. */
export type RefinementSessions = z.infer<typeof refinementSessionsSchema>;

/** Query key of the admins' collection. */
export const refinementSessionsKey = (userId: string) => ["refinement-sessions", userId] as const;

/** Read the admins' collection; anyone else is refused. */
export async function fetchRefinementSessions(signal?: AbortSignal): Promise<RefinementSessions> {
  return refinementSessionsSchema.parse(await datasetJson("/refinement-sessions", signal));
}

/** Collect the sessions of the jobs that run from now on, or stop; what is there stays. */
export async function turnRefinementSessions(collecting: boolean): Promise<RefinementSessions> {
  return refinementSessionsSchema.parse(
    await datasetJson("/refinement-sessions", undefined, false, "PUT", { collecting }),
  );
}

/** All files of one collected run, as one zip. */
export async function fetchCollectedRunArchive(runId: string): Promise<Blob> {
  return fetchZip(`${API_BASE_URL}/refinement-sessions/runs/${encodeURIComponent(runId)}/archive`);
}
