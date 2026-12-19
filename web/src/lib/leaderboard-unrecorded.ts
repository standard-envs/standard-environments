/** Why a scored trial is on no leaderboard: the API's stored label and its own sentence. */

import { z } from "zod";

/** `UnrecordedReasonRead`: the label (null when none was kept) and the text to show. */
export const unrecordedReasonWireSchema = z.object({
  reason: z.string().nullable(),
  text: z.string(),
});

/** `UnrecordedReasonCountRead`: one reason and how many trials it kept off. */
export const unrecordedReasonCountWireSchema = unrecordedReasonWireSchema.extend({
  count: z.number().int().positive(),
});
