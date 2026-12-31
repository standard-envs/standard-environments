import { useMemo } from "react";
import type { Zero } from "@rocicorp/zero";
import { z } from "zod";

import { queries } from "../../../services/zero/src/queries";
import type { Schema } from "../../../services/zero/src/schema";
import { ZERO_QUERY_TTL } from "./zero-connection";
import type { ZeroFileView as FileView } from "./zero-dataset-facets";
import { useZeroRows } from "./zero-reads";

/** What one seat of a team trial shows as its score; a seat with neither a score nor "not used" is ungraded, and one
 *  with no entry has no answer to show. */
export type SeatScore = { readonly notUsed?: boolean; readonly score?: number; readonly conflict?: boolean };

/** One stored part of a trial's seat scores (`trial_seat_scores.py`). */
type SeatScorePart = { readonly part: string; readonly rootTrialId: string; readonly payload?: unknown };

/** The stored payload shape this page reads; a part of another version adds nothing. */
const payloadSchema = z.object({
  version: z.literal(1),
  seats: z.array(z.object({
    seat: z.string(),
    status: z.enum(["not_used", "ungraded"]).optional(),
    score: z.number().optional(),
    conflict: z.boolean().optional(),
  })),
});

/** Open one trial's stored parts in the replica. */
const openSeatScores = (zero: Zero<Schema>, trialId: string) =>
  zero.materialize(queries.trials.seatScores({ trialId }), { ttl: ZERO_QUERY_TTL }) as FileView;
/** Detach one part from its live view. */
const pickPart = ({ part, rootTrialId, payload }: SeatScorePart): SeatScorePart => ({ part, rootTrialId, payload });
const NO_PARTS: readonly SeatScorePart[] = [];

/** One trial's parts while the replica shows them; pending, withdrawn or with no replica there are none, and nothing is fetched. */
function useSeatScoreParts(trialId: string | undefined, enabled: boolean): readonly SeatScorePart[] {
  const rows = useZeroRows<SeatScorePart>(trialId, openSeatScores, pickPart, enabled, { emptyIsAnswer: true });
  return Array.isArray(rows) ? rows : NO_PARTS;
}

/** Each seat's score on a team trial's page, by seat name, live from Zero. A regrade's page follows its link to the trial
 *  that holds the seats, and the link's withdrawal ends that second read in the same render. */
export function useZeroSeatScores(trialId: string, enabled: boolean): ReadonlyMap<string, SeatScore> {
  const own = useSeatScoreParts(trialId, enabled);
  // Review finding (a regrade's page shows the run's counted scores, not its own) stands: Team lists the run's seats
  // there (`trial_projection.py`), and the guide says whose scores they are.
  const root = own.find((row) => row.part === "root_link")?.rootTrialId;
  const linked = useSeatScoreParts(root, enabled);
  return useMemo(() => {
    const seats = new Map<string, SeatScore>();
    for (const { payload } of [...own, ...linked]) {
      for (const { seat, status, score, conflict } of payloadSchema.safeParse(payload).data?.seats ?? []) {
        seats.set(seat, {
          ...seats.get(seat),
          ...(status === "not_used" && { notUsed: true }),
          ...(score !== undefined && { score }),
          ...(conflict && { conflict }),
        });
      }
    }
    return seats;
  }, [own, linked]);
}
