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
  const listeners = new Map<(row: unknown, resultType: string) => void, PageArgs>();
  const connections = new Set<(state: { name: string; reason?: string }) => void>();
  const requests: PageArgs[] = [];
  let state: { name: string; reason?: string } = { name: "connected" };
  let rows = initial;
  // Zero tags each delivery: "unknown" while the server has not answered, "complete" once it has.
  let resultType = "complete";
  /** Publish a connection state to every subscriber. */
  const move = (next: { name: string; reason?: string }) => { state = next; for (const listener of connections) listener(state); };
  return {
    requests,
    connection: { state: { get current() { return state; },
      /** Notify the listener of each connection-state change until unsubscribed. */
      subscribe(listener: (state: { name: string; reason?: string }) => void) { connections.add(listener); return () => { connections.delete(listener); }; } } },
    /** Register a page and deliver its currently replicated row. */
    materialize(args: PageArgs) {
      requests.push(args);
      return {
        /** Deliver the page's row now and on every publish until removed. */
        addListener(listener: (row: unknown, resultType: string) => void) { listeners.set(listener, args); listener(rows(args), resultType); return () => { listeners.delete(listener); }; },
        /** Nothing to release: listeners are removed by their own handles. */
        destroy() {},
      };
    },
    /** Atomically replace all active page results. */
    publish(next: (args: PageArgs) => unknown, as: "unknown" | "complete" = "complete") { rows = next; resultType = as; for (const [listener, args] of listeners) listener(rows(args), resultType); },
    /** Close the shared replica when fresh authorization refuses its identity. */
    close() { move({ name: "closed", reason: "closed" }); return Promise.resolve(); },
    /** Report connection loss independently of data removal. */
    disconnect() { move({ name: "disconnected", reason: "offline" }); },
    /** Enter Zero's connecting state: a first attempt carries no reason, a retry after a failure does. */
    connecting(reason?: string) { move(reason === undefined ? { name: "connecting" } : { name: "connecting", reason }); },
    /** Reopen the connection, after which the hook materializes its page again. */
    reconnect() { move({ name: "connected" }); },
  };
}
