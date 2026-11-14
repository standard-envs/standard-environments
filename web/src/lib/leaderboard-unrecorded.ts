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

export interface UnrecordedReason {
  readonly reason: string | null;
  /** The server's sentence; the web never words a reason itself. */
  readonly text: string;
  /** Trials it kept off, on a run or group; absent for one trial's own reason. */
  readonly count?: number;
}

/** Read the API's reason rows in the order it sent them, most trials first. */
export function unrecordedFromWire(
  wire: readonly z.infer<typeof unrecordedReasonCountWireSchema>[],
): UnrecordedReason[] {
  return wire.map(({ reason, text, count }) => ({ reason, text, count }));
}
