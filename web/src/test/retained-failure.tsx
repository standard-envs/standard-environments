import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import type { ReactElement } from "react";
import { vi } from "vitest";

import { visitFresh } from "@/test/beacons";

/** What a page needs to be opened with its rows cached and their reread failed: the rows' cache key, a way to see each state, and the page's URL. */
type RetainedFailure = { ui: ReactElement; client: QueryClient; key: QueryKey; url: string; loaded: () => Promise<unknown>; failed: () => Promise<unknown> };

/** Show *ui* with its rows loaded, fail their reread, then open the page again as a fresh view, which finds the rows and the failure together in the cache. */
export async function openWithRetainedFailure({ ui, client, key, url, loaded, failed }: RetainedFailure): Promise<void> {
  const first = render(ui);
  await loaded();
  await act(async () => {
    await client.refetchQueries({ queryKey: key });
  });
  await failed();
  first.unmount();
  vi.mocked(navigator.sendBeacon).mockClear();
  visitFresh(url);
  render(ui);
  await failed();
}
