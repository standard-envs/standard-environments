"use client";

import { useContext, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useLiveEvents } from "@/lib/live-events";
import { ViewShown } from "@/lib/page-reads";

// 2026-12-13, STA-901: a second startup GET followed 13–16 s leaderboard reads.
const LEADERBOARD_READY_DEADLINE_MS = 1_000;

type FirstPageRead = { scope: string; key: string; selection: string | null; waiting: boolean };

/** Hold a cold read until its subscription settles or the opening deadline expires (ADR-0049). */
export function useLeaderboardRestEnabled({ key, subject, scope, selection = null, enabled, eligible, hasRow }: {
  key: string; subject: string | readonly string[] | null; scope: string; selection?: string | null;
  enabled: boolean; eligible: boolean; hasRow: boolean;
}): boolean {
  const client = useQueryClient();
  const live = useLiveEvents();
  const shown = useContext(ViewShown);
  const cache = client.getQueryCache();
  const query = cache.get(key);
  const cold = !query || (!query.isFetched() && query.state.data === undefined && query.state.fetchStatus === "idle" && !query.isActive());
  const canWait = enabled && eligible && subject && cold && live && !live.hasStartedRead(key) && shown
    && typeof document !== "undefined" && document.visibilityState !== "hidden";
  const [opening, setOpening] = useState<FirstPageRead>();
  const current = opening?.scope === scope ? opening : undefined;
  const waiting = !!canWait && (!current || current.waiting && current.key === key && current.selection === selection);
  if (!current && (enabled || hasRow)) setOpening({ scope, key, selection, waiting });
  else if (current?.waiting && !waiting) setOpening({ ...current, waiting: false });

  const budget = useRef<{ opening: FirstPageRead; deadline: number } | undefined>(undefined);
  useEffect(/** End the same opening wait on a stream event, another read or its one deadline. */ () => {
    if (!waiting || !current || !live || !subject) return;
    if (budget.current?.opening !== current) budget.current = { opening: current, deadline: performance.now() + LEADERBOARD_READY_DEADLINE_MS };
    /** A release from a replaced page cannot change the new opening. */
    const release = () => setOpening((value) => value === current ? { ...value, waiting: false } : value);
    const timer = setTimeout(release, Math.max(0, budget.current.deadline - performance.now()));
    const stopCache = cache.subscribe(/** A second observer can start this query while the page waits. */ (event) => {
      if (event.query.queryHash === key && event.type === "updated" && event.action.type === "fetch") release();
    });
    let active = true;
    let stopLive: (() => void) | undefined;
    queueMicrotask(/** Register after the component's ordinary live subscription effect. */ () => {
      if (!active) return;
      const latest = cache.get(key);
      if (!latest || latest.isActive() || latest.isFetched() || latest.state.data !== undefined
        || latest.state.fetchStatus !== "idle" || live.hasStartedRead(key)) release();
      else stopLive = live.whenSubjectsSettle(typeof subject === "string" ? [subject] : subject, release);
    });
    return /** Remove the one-shot deadline and listeners when the page moves on. */ () => {
      active = false;
      clearTimeout(timer);
      stopCache();
      stopLive?.();
    };
  }, [waiting, current, live, cache, key, subject]);

  return enabled && !waiting;
}
