"use client";

import { useContext, useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useLiveEvents } from "@/lib/live-events";
import { ViewShown } from "@/lib/page-reads";

// 2026-12-13, STA-901: a second startup GET followed 13–16 s leaderboard reads.
const LEADERBOARD_READY_DEADLINE_MS = 1_000;

type FirstPageRead = { scope: string; key: string; selection: string | null; waiting: boolean };
/** One cold query key paired with the live subjects its opening read waits on. */
export type FirstReadEntry = { readonly key: string; readonly subjects: readonly string[] };
type CachedQuery = {
  isFetched: () => boolean;
  isActive: () => boolean;
  state: { data: unknown; fetchStatus: string };
} | undefined;

/** Whether a query cache entry has neither started nor answered yet. */
function isColdQuery(query: CachedQuery): boolean {
  return !query || (!query.isFetched() && query.state.data === undefined && query.state.fetchStatus === "idle" && !query.isActive());
}

/** Hold a cold read until its subscription settles or the opening deadline expires (ADR-0049). */
export function useLeaderboardRestEnabled({ key, subject, scope, selection = null, enabled, eligible, hasRow }: {
  key: string; subject: string | readonly string[] | null; scope: string; selection?: string | null;
  enabled: boolean; eligible: boolean; hasRow: boolean;
}): boolean {
  const client = useQueryClient();
  const live = useLiveEvents();
  const shown = useContext(ViewShown);
  const cache = client.getQueryCache();
  const cold = isColdQuery(cache.get(key));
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
      if (!latest || !isColdQuery(latest) || live.hasStartedRead(key)) release();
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

/** Hold each cold read until its subscription settles or its opening deadline expires (ADR-0049). */
export function useFirstReadsEnabled(reads: readonly FirstReadEntry[]): readonly boolean[] {
  const client = useQueryClient();
  const live = useLiveEvents();
  const shown = useContext(ViewShown);
  const cache = client.getQueryCache();
  const [settled, setSettled] = useState<ReadonlySet<string>>(() => new Set());
  const budgets = useRef<Map<string, number>>(new Map());
  const present = new Set(reads.map(({ key }) => key));
  // Review finding (prune removed keys in an effect) shown invalid: adjusting state during render retries
  // before commit (matching useLeaderboardRestEnabled above), avoiding an extra commit and effect pass.
  if (settled.size > 0 && [...settled].some((key) => !present.has(key))) {
    setSettled(new Set([...settled].filter((key) => present.has(key))));
  }
  const canWait = /** Whether this entry can pause on the opening live subscription. */ (entry: FirstReadEntry) =>
    entry.subjects.length > 0 && isColdQuery(cache.get(entry.key)) && Boolean(live) && !live?.hasStartedRead(entry.key)
    && shown && typeof document !== "undefined" && document.visibilityState !== "hidden";
  const waitingEntries = reads.filter((entry) => canWait(entry) && !settled.has(entry.key));
  const waitingSignature = JSON.stringify(waitingEntries.map(({ key, subjects }) => [key, subjects]));

  useEffect(/** End each cold wait on a stream settle, another read or its one deadline. */ () => {
    const waiting = JSON.parse(waitingSignature) as [string, string[]][];
    const waitingKeySet = new Set(waiting.map(([key]) => key));
    for (const key of budgets.current.keys()) if (!waitingKeySet.has(key)) budgets.current.delete(key);
    if (!live || waiting.length === 0) return;
    /** Release one key without disturbing sibling pages. */
    const release = (key: string) => setSettled((prev) => (prev.has(key) ? prev : new Set([...prev, key])));
    const timers = waiting.map(([key]) => {
      let deadline = budgets.current.get(key);
      if (deadline === undefined) {
        deadline = performance.now() + LEADERBOARD_READY_DEADLINE_MS;
        budgets.current.set(key, deadline);
      }
      return setTimeout(() => release(key), Math.max(0, deadline - performance.now()));
    });
    const stopCache = cache.subscribe(/** Another observer can start one page while it waits. */ (event) => {
      if (waitingKeySet.has(event.query.queryHash) && event.type === "updated" && event.action.type === "fetch") {
        release(event.query.queryHash);
      }
    });
    let active = true;
    const stopLives: (() => void)[] = [];
    queueMicrotask(/** Register after sibling live subscription effects. */ () => {
      if (!active) return;
      for (const [key, subjects] of waiting) {
        const latest = cache.get(key);
        if (!latest || !isColdQuery(latest) || live.hasStartedRead(key)) release(key);
        else stopLives.push(live.whenSubjectsSettle(subjects, () => release(key)));
      }
    });
    return /** Clear one-shot deadlines and listeners when waited reads change. */ () => {
      active = false;
      for (const timer of timers) clearTimeout(timer);
      stopCache();
      for (const stop of stopLives) stop();
    };
  }, [live, cache, waitingSignature]);

  const waitingKeys = new Set(waitingEntries.map(({ key }) => key));
  return reads.map(({ key }) => !waitingKeys.has(key));
}
