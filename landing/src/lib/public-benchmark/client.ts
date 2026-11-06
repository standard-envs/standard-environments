// Opens the page's Zero socket with no credentials and keeps nothing in the browser.
import { Zero } from "@rocicorp/zero";
import { connectionKind, mountPage, type PublicRun, type StoredPart } from "./render.ts";
import { publicQueries, publicSchema } from "./schema.ts";

declare module "@rocicorp/zero" {
  interface DefaultTypes { schema: typeof publicSchema; }
}

/** How long a visitor waits before the page says results are unavailable; Zero's own default is a minute. */
const DISCONNECT_MS = 10_000;

/** A materialized query, as far as this page uses one. */
interface View { addListener(listener: (rows: readonly unknown[], result: string) => void): unknown; destroy(): void; }

/** Open the socket and keep the page in step with it; `Client` is for tests. */
export function startPublicBenchmark(root: HTMLElement, server: string, Client: typeof Zero = Zero): void {
  const zero = new Client({ server, schema: publicSchema, kvStore: "mem", disconnectTimeoutMs: DISCONNECT_MS });
  const runViews = new Map<number, View>();
  const page = mountPage(root, chunks => {
    for (const [chunk, view] of runViews) {
      if (chunks.has(chunk)) continue;
      view.destroy();
      runViews.delete(chunk);
    }
    for (const chunk of chunks) {
      if (runViews.has(chunk)) continue;
      const view = zero.materialize(publicQueries.publicBenchmark.runs({ chunk })) as View;
      runViews.set(chunk, view);
      view.addListener((rows, result) => {
        const [part] = rows as StoredPart[];
        if (part) page.setRuns(chunk, (part.content as { runs: PublicRun[] }).runs);
        else if (result === "complete") page.setRuns(chunk, []);
      });
    }
  });
  let connected = false;
  zero.connection.state.subscribe(state => {
    page.setConnection(connectionKind(state, connected));
    connected ||= state.name === "connected";
  });
  const documents = zero.materialize(publicQueries.publicBenchmark.page()) as View;
  documents.addListener((rows, result) => page.setParts(rows as StoredPart[], result === "complete"));
}
