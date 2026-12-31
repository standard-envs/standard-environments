import { z } from "zod";

// Review #5232: like live metrics, counts can exceed MAX_SAFE_INTEGER.
// JSON numbers can round beyond that point and overflow to Infinity, which fails validation.
const count = z.number().finite().nonnegative().refine(Number.isInteger, "Expected integer");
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
