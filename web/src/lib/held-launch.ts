import type { SubmitRunGroupInput } from "@/data/run-groups-client";

type BenchmarkTaskSelection = SubmitRunGroupInput["selection"];

/** A launch's selection and count, kept from its start; `settledKey` is the live key when it ended. */
export interface HeldLaunch {
  readonly selection: BenchmarkTaskSelection;
  readonly count: number;
  readonly settledKey: string | null;
}

/** The selection a launcher shows: the one held since a launch began, until the live one moves
 * after it settles, so a readiness refresh mid-launch keeps the launch's response and link. */
export function heldLaunch(
  held: HeldLaunch | null,
  live: { selection: BenchmarkTaskSelection; count: number },
  launching: boolean,
): HeldLaunch | null {
  const liveKey = JSON.stringify(live.selection);
  if (launching) return held ?? { ...live, settledKey: null };
  if (held === null) return null;
  if (held.settledKey === null) return { ...held, settledKey: liveKey };
  return held.settledKey === liveKey ? held : null;
}
