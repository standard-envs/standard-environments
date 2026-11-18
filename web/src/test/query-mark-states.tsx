import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { render, waitFor } from "@testing-library/react";
import type { ReactElement } from "react";
import { expect } from "vitest";

import { QUERY_STATES } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";

/** How a page's read answers: never, with its data, with a failure, or with its data once and a failure after. */
export type ReadMode = "pending" | "answered" | "failed" | "answered-then-failed";

/** What a page's own test supplies to put its one query in each of `QUERY_STATES`; `loaded` and `failed` see the page's query client. */
type QueryPage = {
  serve: (mode: ReadMode) => void;
  open: () => { ui: ReactElement; client: QueryClient };
  key: QueryKey;
  url: string;
  loaded: (client: QueryClient) => Promise<unknown>;
  failed: (client: QueryClient) => Promise<unknown>;
};

/** Wait until the query under *key* holds a failure, for a page that shows none of its own. */
export function queryErrored(key: QueryKey): (client: QueryClient) => Promise<unknown> {
  return (client) => waitFor(() => expect(client.getQueryState(key)?.status).toBe("error"));
}

/** One arrangement for each of `QUERY_STATES`, built from what the page's own test supplies. */
export function queryMarkStates({ serve, open, key, url, loaded, failed }: QueryPage): Record<string, () => Promise<void>> {
  return {
    [QUERY_STATES[0]]: async () => {
      serve("pending");
      render(open().ui);
    },
    [QUERY_STATES[1]]: async () => {
      serve("answered");
      const { ui, client } = open();
      render(ui);
      await loaded(client);
    },
    [QUERY_STATES[2]]: async () => {
      serve("failed");
      const { ui, client } = open();
      render(ui);
      await failed(client);
    },
    [QUERY_STATES[3]]: async () => {
      serve("answered-then-failed");
      const { ui, client } = open();
      await openWithRetainedFailure({ ui, client, key, url, loaded: () => loaded(client), failed: () => failed(client) });
    },
  };
}
