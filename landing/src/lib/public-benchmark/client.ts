// Opens the page's Zero socket with no credentials and keeps nothing in the browser.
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

/** A materialized query, as far as this page uses one. */
interface View { addListener(listener: (rows: readonly unknown[], result: string) => void): unknown; destroy(): void; }

/** Open the socket and keep the page in step with it: the list of cards, or the results of `listing` when one is named;
 *  `Client` and the chart loaders are for tests. */
export function startPublicBenchmark(root: HTMLElement, server: string, listing: string | null, Client: typeof Zero = Zero,
  loadCharts?: ChartLoader, loadMore?: MoreLoader): void {
  const zero = new Client({ server, schema: publicSchema, kvStore: "mem", disconnectTimeoutMs: DISCONNECT_MS });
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
  let byTask: { measure: string; view: View } | null = null;
  /** Show *measure*'s `bytask` part, dropping the last measure's view: By task reads one measure at a time. */
  const showByTask = (measure: string) => {
    if (byTask?.measure === measure) return;
    byTask?.view.destroy();
    const view = zero.materialize(publicQueries.publicBenchmark.bytask({ listing, measure })) as View;
    byTask = { measure, view };
    view.addListener((rows, result) => {
      const [part] = rows as StoredPart[];
      if (part) page.setByTask(measure, part.content as PublicByTaskPart);
      else if (result === "complete") page.setByTask(measure, null);
    });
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
  }, loadCharts, loadMore, showByTask);
  followConnection(page.setConnection);
  const documents = zero.materialize(publicQueries.publicBenchmark.page({ listing })) as View;
  documents.addListener((rows, result) => page.setParts(rows as StoredPart[], result === "complete"));
}
