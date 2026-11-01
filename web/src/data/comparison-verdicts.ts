/** Measured verdicts: each run group of a comparison against its first, by measure. */
import { queryOptions } from "@tanstack/react-query";
import { z } from "zod";

import { datasetJson } from "./dataset-client";

export const measuredVerdictSchema = z.enum(["improved", "regressed", "no_change", "too_few"]);
export type MeasuredVerdict = z.infer<typeof measuredVerdictSchema>;

export const comparisonVerdictWireSchema = z.object({
  comparison_id: z.string(),
  group_id: z.string(),
  baseline_group_id: z.string(),
  measure: z.string(),
  label: z.string(),
  verdict: measuredVerdictSchema,
  tasks: z.number(),
  delta: z.number().nullable(),
  ci_low: z.number().nullable(),
  ci_high: z.number().nullable(),
  mde: z.number().nullable(),
  wins: z.number().nullable(),
  losses: z.number().nullable(),
});

/** One sibling's verdict on one measure; a too-few-tasks row has no numbers. */
export interface ComparisonVerdict {
  readonly comparisonId: string;
  readonly groupId: string;
  readonly baselineGroupId: string;
  readonly measure: string;
  readonly label: string;
  readonly verdict: MeasuredVerdict;
  readonly tasks: number;
  readonly delta: number | null;
  readonly ciLow: number | null;
  readonly ciHigh: number | null;
  readonly mde: number | null;
  readonly wins: number | null;
  readonly losses: number | null;
}

/** One verdict off the wire. */
export function verdictFromWire(wire: z.infer<typeof comparisonVerdictWireSchema>): ComparisonVerdict {
  return {
    comparisonId: wire.comparison_id,
    groupId: wire.group_id,
    baselineGroupId: wire.baseline_group_id,
    measure: wire.measure,
    label: wire.label,
    verdict: wire.verdict,
    tasks: wire.tasks,
    delta: wire.delta,
    ciLow: wire.ci_low,
    ciHigh: wire.ci_high,
    mde: wire.mde,
    wins: wire.wins,
    losses: wire.losses,
  };
}

/** The verdicts of the comparison *groupId* sits in; none until every job is done. */
export async function fetchGroupVerdicts(groupId: string, signal?: AbortSignal): Promise<ComparisonVerdict[]> {
  const wire = z.array(comparisonVerdictWireSchema).parse(
    await datasetJson(`/run-groups/${encodeURIComponent(groupId)}/verdicts`, signal),
  );
  return wire.map(verdictFromWire);
}

/** The verdicts one group's comparison holds, for *userId*; a known *comparisonId* lets siblings share one read. */
export function groupVerdictsQuery(userId: string | undefined, groupId: string, comparisonId?: string | null) {
  return queryOptions({
    queryKey: ["comparison-verdicts", userId, comparisonId ?? groupId] as const,
    queryFn: ({ signal }) => fetchGroupVerdicts(groupId, signal),
    // Review note: an open card holds an empty answer until its next read, on focus or
    // mount. A verdict sends the page no event, and nothing here polls per run by rule.
    staleTime: 30_000,
  });
}
