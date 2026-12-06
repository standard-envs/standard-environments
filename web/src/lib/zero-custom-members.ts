import type { Row, Zero } from "@rocicorp/zero";

import { MAX_MEMBER_PAGE_SIZE, queries } from "../../../services/zero/src/queries";
import type { Schema } from "../../../services/zero/src/schema";
import type { RunReadiness } from "@/data/dataset-client";
import type { ZeroCanonicalForkFact, ZeroCanonicalViewerCount } from "./zero-reads";
import type { ZeroFileView as FileView } from "./zero-dataset-facets";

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

/** One custom member row with its ready v1 task display document. */
export type ZeroCustomMemberDocumentRow = ZeroCustomMember & {
  document?: Row<Schema["tables"]["taskDisplay"]> | null;
};

/** One complete custom benchmark member page, with its exact total and next ordinal cursor. */
export type ZeroCustomMemberPage = { items: ZeroCustomMember[]; total: number; next: number | null };

/** The complete ordered member list of one custom benchmark, composed from keyset replica windows. */
export type ZeroCustomMemberList = { items: ZeroCustomMember[]; total: number };

/** A keyset page request for one custom benchmark's members. */
export type ZeroCustomMemberQuery = { benchmarkId: string; after?: number; limit: number };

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
  const countView = zero.materialize(queries.customBenchmarks.memberCount(query), { ttl: 60 }) as FileView;
  const rowsView = zero.materialize(queries.customBenchmarks.members(query), { ttl: 60 }) as FileView;
  return openCountedKeysetPage<ZeroCustomMember>(
    countView,
    rowsView,
    query.limit,
    { firstPage: query.after === undefined },
  );
}

/** Copy custom member page arrays into plain arrays before the view updates. */
export const pickCustomMemberPage = (page: ZeroCustomMemberPage): ZeroCustomMemberPage => ({
  ...page,
  items: page.items.map(/** Clone mutable tag and appSlug lists. */ (row) => ({
    ...row, tags: [...(row.tags ?? [])], appSlugs: [...(row.appSlugs ?? [])],
  })),
});

/** Chain keyset windows over the local replica so full-order editing makes zero REST walks. */
export function openCustomMemberList(zero: Zero<Schema>, benchmarkId: string): FileView {
  const WINDOW = MAX_MEMBER_PAGE_SIZE;
  const countView = zero.materialize(queries.customBenchmarks.memberCount({ benchmarkId }), { ttl: 60 }) as FileView;
  type PageSlot = { after: number | undefined; view: FileView; stop?: () => void; rows: ZeroCustomMember[] | undefined };
  const slots: PageSlot[] = [];
  let total: number | undefined;
  let activeListener: ((value: unknown, resultType: string) => void) | null = null;
  let emitQueued = false;
  /** Tear down trailing keyset windows from *start* onward. */
  const dropFrom = (start: number) => {
    for (let i = slots.length - 1; i >= start; i -= 1) {
      slots[i].stop?.();
      slots[i].view.destroy();
      slots.pop();
    }
  };
  /** Emit only when the total and every chained window settle consistently. */
  const emit = () => {
    if (!activeListener) return;
    if (total === undefined || slots.length === 0) { activeListener([], "unknown"); return; }
    const collected: ZeroCustomMember[] = [];
    const seenIds = new Set<string>();
    let previousOrdinal = -Infinity;
    for (let i = 0; i < slots.length; i += 1) {
      const rows = slots[i].rows;
      if (rows === undefined) { activeListener([], "unknown"); return; }
      const pageItems = rows.slice(0, WINDOW);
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
      if (rows.length > WINDOW) {
        const nextAfter = pageItems[pageItems.length - 1]?.ordinal;
        if (nextAfter === undefined) { activeListener([], "unknown"); return; }
        if (slots[i + 1]?.after !== nextAfter) {
          dropFrom(i + 1);
          activeListener([], "unknown");
          openSlot(i + 1, nextAfter);
          return;
        }
      } else {
        if (slots.length > i + 1) dropFrom(i + 1);
      }
    }
    if (collected.length !== total) { activeListener([], "unknown"); return; }
    activeListener([{ items: collected, total }], "complete");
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
  /** Materialize window *index* starting after *after*. */
  const openSlot = (index: number, after: number | undefined) => {
    const query = after === undefined ? { benchmarkId, limit: WINDOW } : { benchmarkId, after, limit: WINDOW };
    const slot: PageSlot = { after, view: zero.materialize(queries.customBenchmarks.members(query), { ttl: 60 }) as FileView, rows: undefined };
    slots[index] = slot;
    slot.stop = slot.view.addListener(/** Store this window's rows and re-check completeness. */ (value, resultType) => {
      slot.rows = resultType === "complete" && Array.isArray(value) ? value as ZeroCustomMember[] : undefined;
      scheduleEmit();
    });
  };
  return {
    /** Subscribe to the total and first window, expanding on demand past 500 members. */
    addListener(listener) {
      activeListener = listener;
      const stopCount = countView.addListener(/** Take the visible member total. */ (value, resultType) => {
        total = resultType === "complete" && typeof value === "number" ? value : undefined;
        scheduleEmit();
      });
      openSlot(0, undefined);
      return /** Unsubscribe the total and every open keyset window. */ () => {
        activeListener = null;
        stopCount();
        dropFrom(0);
      };
    },
    /** Destroy the total view and all open keyset windows. */
    destroy() {
      activeListener = null;
      dropFrom(0);
      countView.destroy();
    },
  };
}

/** Copy chained custom member list arrays into plain arrays. */
export const pickCustomMemberList = (list: ZeroCustomMemberList): ZeroCustomMemberList => ({
  total: list.total,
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

/** Open visible-page custom member task documents in the local Zero replica. */
export function openCustomMemberDocuments(zero: Zero<Schema>, key: string): FileView {
  const query = JSON.parse(key) as { benchmarkId: string; taskIds: string[] };
  return zero.materialize(queries.customBenchmarks.memberDocuments(query), { ttl: 60 }) as FileView;
}

/** Clone a member document row before the view updates. */
export const pickCustomMemberDocument = (row: ZeroCustomMemberDocumentRow): ZeroCustomMemberDocumentRow => ({
  ...row, tags: [...(row.tags ?? [])], appSlugs: [...(row.appSlugs ?? [])],
});
