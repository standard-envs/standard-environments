// Opens the page's Zero socket with no credentials and keeps the public rows it receives in the browser's IndexedDB.
import { Zero } from "@rocicorp/zero";
import type { ChartLoader, MoreLoader } from "./analysis.ts";
import type { PublicByTaskPart } from "./leaderboard.ts";
import { connectionKind, mountCards, mountPage, type Connection, type PublicRun, type StoredPart } from "./render.ts";
import { publicQueries, publicSchema } from "./schema.ts";

declare module "@rocicorp/zero" {
  interface DefaultTypes { schema: typeof publicSchema; }
}

/** How long a visitor waits before the page says results are unavailable; Zero's own default is a minute. */
const DISCONNECT_MS = 10_000;

/** *measure*'s stored per-task part among *rows*: its `bytask:<measure>:<n>` chunks joined, or the single
 *  unchunked `bytask:<measure>` row when no chunk exists (chunks win when both, so no task is read twice); null when none. */
function joinByTask(rows: readonly StoredPart[], measure: string): PublicByTaskPart | null {
  const chunks = rows.filter(row => row.part.startsWith(`bytask:${measure}:`)).map(row => row.content as PublicByTaskPart);
  if (chunks.length) {
    /** Code-point order, as the writer's Python sort compares: UTF-16 units would put a supplementary name before a private-use one. */
    const order = (a: string, b: string): number => {
      const ap = Array.from(a, char => char.codePointAt(0)!);
      const bp = Array.from(b, char => char.codePointAt(0)!);
      const n = Math.min(ap.length, bp.length);
      for (let i = 0; i < n; i++) if (ap[i] !== bp[i]) return ap[i] - bp[i];
      return ap.length - bp.length;
    };
    return { groups: chunks[0].groups, tasks: chunks.flatMap(part => part.tasks).sort((a, b) => order(a.org, b.org) || order(a.name, b.name)) };
  }
  return (rows.find(row => row.part === `bytask:${measure}`)?.content as PublicByTaskPart | undefined) ?? null;
}

/** A materialized query, as far as this page uses one. */
interface View { addListener(listener: (rows: readonly unknown[], result: string) => void): unknown; destroy(): void; }

/** Open the socket and keep the page in step with it: the list of cards, or the results of `listing` when one is named;
 *  `Client` and the chart loaders are for tests. */
export function startPublicBenchmark(root: HTMLElement, server: string, listing: string | null,
  { Client = Zero, loadCharts, loadMore }: { Client?: typeof Zero; loadCharts?: ChartLoader; loadMore?: MoreLoader } = {}): void {
  const zero = new Client({ server, schema: publicSchema, kvStore: "idb", disconnectTimeoutMs: DISCONNECT_MS });
  /** Tell the view what the socket is doing. */
  const followConnection = (setConnection: (kind: Connection) => void) => {
    let connected = false;
    zero.connection.state.subscribe(state => {
      setConnection(connectionKind(state, connected));
      connected ||= state.name === "connected";
    });
  };
  if (listing === null) {
    const list = mountCards(root);
    followConnection(list.setConnection);
    const cards = zero.materialize(publicQueries.publicBenchmark.cards()) as View;
    cards.addListener((rows, result) => list.setCards(rows as StoredPart[], result === "complete"));
    return;
  }
  const runViews = new Map<number, View>();
  const byTaskViews = new Map<string, View>();
  /** Show *measure*'s per-task rows as one part once their result is complete, keeping one view per measure asked (See more
   *  reads six, and the page's measures are the only keys): a partial result may lack a chunk. */
  const showByTask = (measure: string) => {
    if (byTaskViews.has(measure)) return;
    const view = zero.materialize(publicQueries.publicBenchmark.bytask({ listing, measure })) as View;
    byTaskViews.set(measure, view);
    view.addListener((rows, result) => {
      if (result === "complete") page.setByTask(measure, joinByTask(rows as StoredPart[], measure));
    });
  };
  // The page result decides where By task reads from, so no release order is needed: an old Zero's page query returns
  // the `bytask` parts, a new one leaves them out and knows the `bytask` query, and an old API writes no `measures`.
  let pageRows: StoredPart[] = [];
  let pageComplete = false;
  const wanted = new Set<string>();
  /** Hand See more *measure*'s per-task rows from a complete page's own rows, else ask the `bytask` query once a complete
   *  page shows the server knows it; a partial page or one with no `measures` part decides nothing. */
  const askByTask = (measure: string) => {
    wanted.add(measure);
    if (!pageComplete) return;
    if (pageRows.some(row => row.part.startsWith("bytask:"))) {
      page.setByTask(measure, joinByTask(pageRows, measure));
    } else if (pageRows.some(row => row.part === "measures")) {
      showByTask(measure);
    }
  };
  const page = mountPage(root, chunks => {
    for (const [chunk, view] of runViews) {
      if (chunks.has(chunk)) continue;
      view.destroy();
      runViews.delete(chunk);
    }
    for (const chunk of chunks) {
      if (runViews.has(chunk)) continue;
      const view = zero.materialize(publicQueries.publicBenchmark.runs({ listing, chunk })) as View;
      runViews.set(chunk, view);
      view.addListener((rows, result) => {
        const [part] = rows as StoredPart[];
        if (part) page.setRuns(chunk, (part.content as { runs: PublicRun[] }).runs);
        else if (result === "complete") page.setRuns(chunk, []);
      });
    }
  }, { loadCharts, loadMore, showByTask: askByTask });
  followConnection(page.setConnection);
  const documents = zero.materialize(publicQueries.publicBenchmark.page({ listing })) as View;
  documents.addListener((rows, result) => {
    pageRows = rows as StoredPart[];
    pageComplete = result === "complete";
    page.setParts(pageRows, pageComplete);
    wanted.forEach(askByTask);
  });
}
