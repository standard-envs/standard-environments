import { z } from "zod";

import { datasetJson } from "./dataset-client";

const refinementStatusSchema = z.object({ configured: z.boolean() });

/** Read whether this app has a refinement service address. */
export async function fetchRefinementStatus(signal?: AbortSignal) {
  return refinementStatusSchema.parse(await datasetJson("/refinement/status", signal));
}
