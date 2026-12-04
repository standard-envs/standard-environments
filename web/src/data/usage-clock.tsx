"use client";

import { createContext, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

import { MAX_TIMEOUT_MS } from "@/lib/timers";
import { useZeroComputeUsageMarkups } from "@/lib/zero-reads";

import { lastUsageBoundary, nextUsageBoundary, type StoredMarkup } from "./compute-usage-stored";

export interface UsageClock {
  readonly now: number;
  readonly last: number;
  /** Timer crossings survive a response that lands between the boundary and the effect. */
  readonly crossed: number;
  /** When the markup schedule changed after mount, or 0. */
  readonly knownAt: number;
}

const UsageClockContext = createContext<UsageClock | null>(null);

// A REST-only page has no future markup rows: the bill-month boundary is the only known one,
// and a UTC-midnight refetch would be a schedule, so a mid-month markup needs Zero's list.

/** One clock with one timer at the next bill-month or known markup boundary. */
function useLocalUsageClock(markups: readonly StoredMarkup[] | undefined, enabled: boolean): UsageClock {
  const [clock, setClock] = useState(/** Start at the mount time. */ () => ({ now: Date.now(), crossed: 0 }));
  const schedule = markups === undefined ? "" : markups.map(/** Encode a row's identity and start. */ (row) => `${row.markupId}:${row.effectiveFrom}`).join("|");
  // eslint-disable-next-line react-hooks/purity -- a newly answered markups read can be older than the mount time.
  const resumedAt = useMemo(/** Capture the time the markup schedule changes. */ () => { void schedule; return Date.now(); }, [schedule]);
  const now = Math.max(clock.now, resumedAt);
  const next = nextUsageBoundary(markups ?? [], now);
  const [scheduleState, setScheduleState] = useState({ signature: schedule, at: 0 });
  if (schedule !== scheduleState.signature) setScheduleState({ signature: schedule, at: resumedAt });
  const knownAt = scheduleState.at;
  const [last, setLast] = useState(/** Start at the latest known boundary. */ () => lastUsageBoundary(markups ?? [], now));
  const measured = lastUsageBoundary(markups ?? [], now);
  if (measured > last) setLast(measured);
  const currentLast = Math.max(last, measured);
  useEffect(/** Arm the next boundary timer. */ () => {
    if (!enabled) return;
    /** Advance the clock at the scheduled boundary. */
    const timer = setTimeout(/** Advance at the boundary. */ () => {
      const at = Date.now();
      setClock(/** Advance the clock and count a reached boundary. */ (previous) => ({ now: at, crossed: previous.crossed + (at >= next ? 1 : 0) }));
    }, Math.min(Math.max(0, next - Date.now()), MAX_TIMEOUT_MS));
    return /** Clear the timer on unmount or re-arm. */ () => clearTimeout(timer);
  }, [enabled, next, clock]);
  return { now, last: currentLast, crossed: clock.crossed, knownAt };
}

/** Supply the page's one clock; the markups read decides the next known boundary. */
export function UsageClockProvider({ children }: { children: ReactNode }) {
  const markups = useZeroComputeUsageMarkups(true);
  const rows = Array.isArray(markups) ? (markups as StoredMarkup[]) : undefined;
  const clock = useLocalUsageClock(rows, true);
  return <UsageClockContext.Provider value={clock}>{children}</UsageClockContext.Provider>;
}

/** The page's shared boundary clock; a hook mounted alone keeps its own. */
export function useUsageClock(markups: readonly StoredMarkup[] | undefined): UsageClock {
  const shared = useContext(UsageClockContext);
  const local = useLocalUsageClock(markups, shared === null);
  return shared ?? local;
}
