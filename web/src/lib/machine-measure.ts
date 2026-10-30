import { z } from "zod";

/** A machine measure retains its technical value independently of human choices. */
export const machineMeasureSchema = z.object({
  source: z.literal("machine"),
  role: z.enum(["task_score", "execution_integrity"]),
  label: z.string(),
  value: z.number().nullable(),
  status: z.string(),
  solved: z.boolean().nullable(),
  quality_value: z.number().nullable(),
  context_origin: z.string(),
});
export type MachineMeasure = z.infer<typeof machineMeasureSchema>;

/** Missing projections preserve the meaning of historical numeric tasks. */
export function isTaskScore(row: { machine_measure?: MachineMeasure | null }): boolean {
  return row.machine_measure?.role !== "execution_integrity";
}
