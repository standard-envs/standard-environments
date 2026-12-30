import { z } from "zod";

const count = z.number().int().nonnegative();
const tally = z.object({
  outcome: count,
  round: count,
  finding: count,
  reopen: count,
  regression: count,
  mistake: count,
  wrong: count,
});

/** Graded events supplied at run end or read from a refinement record. */
export const workflowOutcomesSchema = z.object({
  counts: tally,
  seats: z.array(tally.extend({ seat: z.string(), models: z.array(z.string()), pr_rounds: count })),
});
