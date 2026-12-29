import type { Zero } from "@rocicorp/zero";

import { queries } from "../../../services/zero/src/queries";
import type { Schema } from "../../../services/zero/src/schema";
import type { RunReadiness } from "@/data/dataset-client";
import type { ZeroCanonicalForkFact, ZeroCanonicalViewerCount } from "./zero-reads";
import type { ZeroFileView as FileView } from "./zero-dataset-facets";
import { ZERO_QUERY_TTL } from "./zero-connection";

/** One custom benchmark member row replicated in `custom_benchmark_task_members`. */
export type ZeroCustomMember = {
  benchmarkId: string; ordinal: number; taskId: string; taskDigest: string; contributorId: string;
  org: string; name: string; title: string; domain?: string | null; category?: string | null;
  difficulty?: string | null; tags: readonly string[]; appSlugs: readonly string[];
  primaryDomainKey?: string | null; primaryCapabilityKey?: string | null; visibility: string;
  provenance: string; state: string; version: number; digest: string;
  forkedFromDigest?: string | null; createdAt: number;
  signedInRunCount?: number; signedInGradedTrialCount?: number;
  runReadiness?: RunReadiness | null;
  runKeys?: readonly { key: string }[];
  viewerCounts?: readonly ZeroCanonicalViewerCount[];
  forkFacts?: ZeroCanonicalForkFact | null;
};

/** One complete custom benchmark member page, with its exact total and next ordinal cursor. */
export type ZeroCustomMemberPage = { items: ZeroCustomMember[]; total: number; next: number | null };

/** The ordered member list of one custom benchmark from keyset replica windows; `partial` while only its first page is in. */
export type ZeroCustomMemberList = { items: ZeroCustomMember[]; partial: boolean };

/** The member table's default page size, not a cap: the list's first window reads one page and later windows the rest. */
export const DEFAULT_MEMBER_PAGE_SIZE = 100;

/** Follow-on client window size for chained member reads (not a cap; server maximum stays MAX_MEMBER_PAGE_SIZE). */
export const FOLLOW_ON_MEMBER_PAGE_SIZE = 200;

/** A keyset page request for one custom benchmark's members. */
export type ZeroCustomMemberQuery = { benchmarkId: string; after?: number; limit: number };

/** One visible-page fork-fact row returned by `customBenchmarks.memberForkFacts`. */
export type ZeroCustomMemberForkFactRow = {
  taskId: string;
  forkedFromDigest?: string | null;
  forkFacts?: ZeroCanonicalForkFact | null;
};

/** A visible-page fork-facts request for the shown fork task ids on one custom benchmark. */
export type ZeroCustomMemberForkFactsQuery = { benchmarkId: string; taskIds: readonly string[] };

/** Compose a scalar count view and a limit+1 keyset window view into one atomic page view. */
export function openCountedKeysetPage<MemberRow extends { ordinal: number }>(
  countView: FileView,
  rowsView: FileView,
  limit: number,
  consistency?: { firstPage: boolean },
): FileView {
  let total: number | undefined;
  let rows: MemberRow[] | undefined;
  return {
    /** Publish only when the count and keyset window are both complete and mutually consistent. */
    addListener(listener) {
      let active = true;
      let queued = false;
      const emit = /** Share the composed keyset page once count and rows agree. */ () => {
        if (!active) return;
        if (total === undefined || rows === undefined) { listener([], "unknown"); return; }
        const items = rows.slice(0, limit);
        const hasMore = items.length > 0 && rows.length > limit;
        // Hold back mixed replica revisions until count and window boundaries agree.
        if (
          consistency !== undefined &&
          (total < items.length ||
            (hasMore && total <= items.length) ||
            (consistency.firstPage && !hasMore && total !== items.length))
        ) {
          listener([], "unknown");
          return;
        }
        const next = hasMore ? items[items.length - 1].ordinal : null;
        listener([{ items, total, next }], "complete");
      };
      // Coalesce same-commit count and rows updates so a later page never briefly emits removed rows.
      const scheduleEmit = /** Flush once per microtask when consistency checks are enabled. */ () => {
        if (consistency === undefined) { emit(); return; }
        if (queued) return;
        queued = true;
        queueMicrotask(/** Emit the settled count and rows snapshot. */ () => {
          queued = false;
          emit();
        });
      };
      const stopCount = countView.addListener(/** Take the scalar visible count. */ (value, resultType) => {
        total = resultType === "complete" && typeof value === "number" ? value : undefined;
        scheduleEmit();
      });
      const stopRows = rowsView.addListener(/** Take the keyset member window. */ (value, resultType) => {
        rows = resultType === "complete" && Array.isArray(value) ? value as MemberRow[] : undefined;
        scheduleEmit();
      });
      return /** Unsubscribe both views. */ () => { active = false; stopCount(); stopRows(); };
    },
    /** Release both views. */
    destroy() { countView.destroy(); rowsView.destroy(); },
  };
}

/** Open one custom benchmark's count and keyset member window as a single atomic view. */
export function openCustomMemberPage(zero: Zero<Schema>, key: string): FileView {
  const query = JSON.parse(key) as ZeroCustomMemberQuery;
  const countView = zero.materialize(queries.customBenchmarks.memberCount(query), { ttl: ZERO_QUERY_TTL }) as FileView;
  const rowsView = zero.materialize(queries.customBenchmarks.members({ ...query, forkFacts: false }), { ttl: ZERO_QUERY_TTL }) as FileView;
  return openCountedKeysetPage<ZeroCustomMember>(
    countView,
    rowsView,
    query.limit,
    { firstPage: query.after === undefined },
  );
}

/** Open visible-page fork facts for the shown fork task ids on one custom benchmark. */
export function openCustomMemberForkFacts(zero: Zero<Schema>, key: string): FileView {
  const query = JSON.parse(key) as ZeroCustomMemberForkFactsQuery;
  return zero.materialize(queries.customBenchmarks.memberForkFacts({
    benchmarkId: query.benchmarkId,
    taskIds: [...query.taskIds],
  }), { ttl: ZERO_QUERY_TTL }) as FileView;
}

/** Detach one visible-page fork-fact row from its live replica view. */
export const pickCustomMemberForkFactRow = (row: ZeroCustomMemberForkFactRow): ZeroCustomMemberForkFactRow => ({
  taskId: row.taskId,
  forkedFromDigest: row.forkedFromDigest ?? null,
  ...(row.forkFacts ? { forkFacts: {
    ...row.forkFacts,
    ...(row.forkFacts.viewerOrigins ? { viewerOrigins: row.forkFacts.viewerOrigins.map(
      /** Detach one viewer's origin. */ (viewer) => ({
        ...viewer, ...(viewer.origin ? { origin: { ...viewer.origin } } : {}),
      }),
    ) } : {}),
  } } : { forkFacts: row.forkFacts }),
});

/** Copy custom member page arrays into plain arrays before the view updates. */
export const pickCustomMemberPage = (page: ZeroCustomMemberPage): ZeroCustomMemberPage => ({
  ...page,
  items: page.items.map(/** Clone mutable tag and appSlug lists. */ (row) => ({
    ...row, tags: [...(row.tags ?? [])], appSlugs: [...(row.appSlugs ?? [])],
  })),
});

/** Chain keyset windows over the local replica so full-order editing makes zero REST walks. */
export function openCustomMemberList(zero: Zero<Schema>, benchmarkId: string): FileView {
  /** The rows window *index* asks for: the table's first page, then 200-row follow-on windows. */
  const windowSize = (index: number) => index === 0 ? DEFAULT_MEMBER_PAGE_SIZE : FOLLOW_ON_MEMBER_PAGE_SIZE;
  type PageSlot = { after: number | undefined; view: FileView; stop?: () => void; rows: ZeroCustomMember[] | undefined };
  const slots: PageSlot[] = [];
  let activeListener: ((value: unknown, resultType: string) => void) | null = null;
  let emitQueued = false;
  // Only before this view's first whole list do the rows so far show; after it, shown rows stay while a window reopens.
  let whole = false;
  /** Tear down trailing keyset windows from *start* onward. */
  const dropFrom = (start: number) => {
    for (let i = slots.length - 1; i >= start; i -= 1) {
      slots[i].stop?.();
      slots[i].view.destroy();
      slots.pop();
    }
  };
  /** Publish the rows before a window still loading as the partial list, or hold until it loads. */
  const partialOrHold = (collected: ZeroCustomMember[]) => {
    if (!whole && collected.length > 0) activeListener?.([{ items: collected, partial: true }], "complete");
    else activeListener?.([], "unknown");
  };
  /** Emit the whole list once every chained window settles consistently, and the first page before that. */
  const emit = () => {
    if (!activeListener) return;
    if (slots.length === 0) { activeListener([], "unknown"); return; }
    const collected: ZeroCustomMember[] = [];
    const seenIds = new Set<string>();
    let previousOrdinal = -Infinity;
    for (let i = 0; i < slots.length; i += 1) {
      const rows = slots[i].rows;
      if (rows === undefined) { partialOrHold(collected); return; }
      const size = windowSize(i);
      const pageItems = rows.slice(0, size);
      for (const item of pageItems) {
        // Review finding (same-count sibling windows across microtasks), shown invalid: ZeroContext.processChanges
        // advances #mainSources atomically and notifies all materialized views synchronously in #endTransaction()
        // before queueMicrotask flushes; checks below catch only newly-opened trailing slots mid-hydrate.
        if (item.ordinal <= previousOrdinal || seenIds.has(item.taskId)) {
          activeListener([], "unknown");
          return;
        }
        previousOrdinal = item.ordinal;
        seenIds.add(item.taskId);
        collected.push(item);
      }
      if (rows.length > size) {
        const nextAfter = pageItems[pageItems.length - 1]?.ordinal;
        if (nextAfter === undefined) { activeListener([], "unknown"); return; }
        if (slots[i + 1]?.after !== nextAfter) {
          dropFrom(i + 1);
          partialOrHold(collected);
          openSlot(i + 1, nextAfter);
          return;
        }
      } else {
        // A window shorter than it asked for ends the list, so no count query is needed.
        if (slots.length > i + 1) dropFrom(i + 1);
      }
    }
    whole = true;
    activeListener([{ items: collected, partial: false }], "complete");
  };
  // Coalesce same-commit count and window updates so same-size swaps never republish removed rows.
  const scheduleEmit = /** Flush chained window state once per microtask. */ () => {
    if (!activeListener || emitQueued) return;
    emitQueued = true;
    queueMicrotask(/** Emit the settled multi-window member list. */ () => {
      emitQueued = false;
      emit();
    });
  };
  /** Materialize window *index* starting after *after*, omitting fork facts loaded per visible page. */
  const openSlot = (index: number, after: number | undefined) => {
    const limit = windowSize(index);
    const query = after === undefined
      ? { benchmarkId, limit, forkFacts: false }
      : { benchmarkId, after, limit, forkFacts: false };
    const slot: PageSlot = { after, view: zero.materialize(queries.customBenchmarks.members(query), { ttl: ZERO_QUERY_TTL }) as FileView, rows: undefined };
    slots[index] = slot;
    slot.stop = slot.view.addListener(/** Store this window's rows and re-check completeness. */ (value, resultType) => {
      slot.rows = resultType === "complete" && Array.isArray(value) ? value as ZeroCustomMember[] : undefined;
      scheduleEmit();
    });
  };
  return {
    /** Subscribe to the first window, opening each later one after the window before it arrives. */
    addListener(listener) {
      activeListener = listener;
      openSlot(0, undefined);
      return /** Unsubscribe every open keyset window. */ () => {
        activeListener = null;
        dropFrom(0);
      };
    },
    /** Destroy all open keyset windows. */
    destroy() {
      activeListener = null;
      dropFrom(0);
    },
  };
}

/** Copy chained custom member list arrays into plain arrays. */
export const pickCustomMemberList = (list: ZeroCustomMemberList): ZeroCustomMemberList => ({
  partial: list.partial,
  items: list.items.map(/** Detach member facts from the replica view. */ (row) => ({
    ...row, tags: [...(row.tags ?? [])], appSlugs: [...(row.appSlugs ?? [])],
    ...(row.runReadiness ? { runReadiness: { ...row.runReadiness } } : {}),
    ...(row.runKeys ? { runKeys: row.runKeys.map(/** Detach a run key. */ (key) => ({ ...key })) } : {}),
    ...(row.viewerCounts ? { viewerCounts: row.viewerCounts.map(/** Detach a viewer count. */ (count) => ({ ...count })) } : {}),
    ...(row.forkFacts ? { forkFacts: {
      ...row.forkFacts,
      ...(row.forkFacts.viewerOrigins ? { viewerOrigins: row.forkFacts.viewerOrigins.map(
        /** Detach one viewer's origin. */ (viewer) => ({
          ...viewer, ...(viewer.origin ? { origin: { ...viewer.origin } } : {}),
        }),
      ) } : {}),
    } } : {}),
  })),
});
