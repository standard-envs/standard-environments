import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { CorpusTask } from "./dataset-client";

/** The replica answer a test states; `undefined` means the replica has no key to read. */
const replica = vi.hoisted(() => ({ page: undefined as unknown }));

vi.mock("@/lib/zero-reads", /** Keep the real readers and replace the canonical member page. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroCanonicalMemberPage: /** Answer only for a query the hook asked for. */ (query: unknown) =>
    query === undefined ? undefined : replica.page,
}));

import * as datasetApi from "./dataset-client";
import { useCanonicalTaskPage } from "./hooks";

/** A corpus row carrying the id a test asserts. */
function corpusTask(id: string): CorpusTask {
  return {
    id, org: "org", name: id, title: id, domain: null, category: null, difficulty: null,
    state: "accepted" as CorpusTask["state"], version: 1, digest: "digest", tags: [], appSlugs: [],
    createdAt: new Date(0).toISOString(), provenance: "harbor" as CorpusTask["provenance"],
    primaryDomainKey: null, primaryCapabilityKey: null, visibility: "benchmark" as CorpusTask["visibility"],
    isFork: false, sourceBenchmark: null, forkOrigin: null,
  };
}

/** A replica member page holding the row a test asserts. */
function zeroPage(id: string) {
  return {
    items: [{
      datasetId: "dataset-1", ordinal: 0, taskId: id, taskDigest: "digest", org: "org", name: id, title: id,
      domain: null, category: null, difficulty: null, tags: [], appSlugs: [], primaryDomainKey: null,
      primaryCapabilityKey: null, visibility: "benchmark", provenance: "harbor", state: "accepted",
      version: 1, digest: "digest", forkedFromDigest: null, createdAt: 0, searchText: "",
    }],
    total: 120,
    next: 1,
  };
}

/** A fresh query client for one hook render. */
function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(/** Clear the replica and the REST stub before one page test. */ () => {
  replica.page = undefined;
  vi.restoreAllMocks();
});

afterEach(/** Restore the real REST client. */ () => {
  vi.restoreAllMocks();
});

it("keeps page two's REST rows when the replica returns on a cursor-less page", async () => {
  replica.page = zeroPage("first-page");
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
    items: [corpusTask("page-two")], total: 120, limit: 50, offset: 50,
  });
  const { result } = renderHook(
    () => useCanonicalTaskPage("person-1", { datasetId: "dataset-1", offset: 50, limit: 50 }, true),
    { wrapper },
  );
  await waitFor(() => expect(result.current.data?.items.map((row) => row.id)).toEqual(["page-two"]));
});

it("reads page two from the replica once its ordinal cursor is known", async () => {
  replica.page = zeroPage("page-two");
  vi.spyOn(datasetApi, "fetchCorpusTaskPage").mockResolvedValue({
    items: [corpusTask("first-page")], total: 120, limit: 50, offset: 0,
  });
  const { result } = renderHook(
    () => useCanonicalTaskPage("person-1", { datasetId: "dataset-1", offset: 50, after: 49, limit: 50 }, true),
    { wrapper },
  );
  await waitFor(() => expect(result.current.data?.items.map((row) => row.id)).toEqual(["page-two"]));
});
