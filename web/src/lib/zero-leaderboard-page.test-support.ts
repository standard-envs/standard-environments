import page from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";

export const PAGE_BENCHMARK = "11111111-1111-4111-8111-111111111111";
type PageArgs = { benchmarkId: string; groupId: string | null; partitionId: string | null };
type Item = (typeof page.items)[number];

/** Row indexes in the order a column sorts, absent last, ties in rank order, as the API stores them. */
function order(items: Item[], value: (item: Item) => number | null, descending: boolean) {
  const present = items.map((item, index) => ({ index, v: value(item) })).filter((entry) => entry.v !== null) as { index: number; v: number }[];
  present.sort((a, b) => (descending ? b.v - a.v : a.v - b.v) || a.index - b.index);
  return [...present.map((entry) => entry.index), ...items.flatMap((item, index) => value(item) === null ? [index] : [])];
}

/** The row Zero replicates for a stored page: the original API page, the stored orders and the flags. */
export function pageRow(args: PageArgs, { total = page.total, items = page.items, calculation = 1, scoresUpdating = false, scoresStale = false }:
  { total?: number; items?: Item[]; calculation?: number; scoresUpdating?: boolean; scoresStale?: boolean } = {}) {
  return {
    benchmarkId: args.benchmarkId, groupId: args.groupId ?? groups.groups[0].group_id, partitionId: args.partitionId ?? page.partition_id,
    pageId: `00000000-0000-4000-8000-${String(calculation).padStart(12, "0")}`,
    page: { ...page, items, total }, scoresUpdating, scoresStale, computedAt: calculation * 1000,
    pageOrders: {
      "rank:asc": order(items, (item) => item.rank, false), "rank:desc": order(items, (item) => item.rank, true),
      "mean_score:asc": order(items, (item) => item.mean_score, false), "mean_score:desc": order(items, (item) => item.mean_score, true),
    },
  };
}

/** Drive the production hook's subscription and connection lifecycle without a network service. */
export function pageReplica(initial: (args: PageArgs) => unknown = pageRow) {
  const listeners = new Map<(row: unknown) => void, PageArgs>();
  const connections = new Set<(state: { name: string }) => void>();
  const requests: PageArgs[] = [];
  let state = { name: "connected" };
  let rows = initial;
  return {
    requests,
    connection: { state: { get current() { return state; },
      /** Notify the listener of each connection-state change until unsubscribed. */
      subscribe(listener: (state: { name: string }) => void) { connections.add(listener); return () => { connections.delete(listener); }; } } },
    /** Register a page and deliver its currently replicated row. */
    materialize(args: PageArgs) {
      requests.push(args);
      return {
        /** Deliver the page's row now and on every publish until removed. */
        addListener(listener: (row: unknown) => void) { listeners.set(listener, args); listener(rows(args)); return () => { listeners.delete(listener); }; },
        /** Nothing to release: listeners are removed by their own handles. */
        destroy() {},
      };
    },
    /** Atomically replace all active page results. */
    publish(next: (args: PageArgs) => unknown) { rows = next; for (const [listener, args] of listeners) listener(rows(args)); },
    /** Close the shared replica when fresh authorization refuses its identity. */
    close() { state = { name: "closed" }; for (const listener of connections) listener(state); return Promise.resolve(); },
    /** Report connection loss independently of data removal. */
    disconnect() { state = { name: "disconnected" }; for (const listener of connections) listener(state); },
  };
}
