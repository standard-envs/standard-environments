import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_WAIT_DEADLINE_MS } from "@/lib/zero-connection";
import { ZeroReadProvider } from "@/lib/zero-reads";
import { useDatasetPipelineDefinitions } from "./dataset-pipeline-hooks";
import { syncJwt } from "@/lib/zero-reads.test-support";

type Listener = (value: unknown, resultType: string) => void;
const sync = vi.hoisted(/** Keep the real hook's materialized views under test control. */ () => ({
  views: [] as { name: string; listener?: Listener }[],
}));
vi.mock("@/lib/identity", /** Supply a signed-in account for the production provider. */ () => ({
  useIdentity: /** Return the current viewer. */ () => ({ identity: { userId: "alice" } }),
}));
vi.mock("@rocicorp/zero", /** Replace the replica client for this test. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@rocicorp/zero")>()),
  Zero: /** A connected replica whose views answer on demand. */ class {
    connection = { state: { current: { name: "connected" },
      subscribe: /** Keep the fake replica connected throughout the stalled read. */ () => /** There is no connection listener to release. */ () => undefined,
    } };
    /** Capture production named queries without delivering a server answer yet. */
    materialize(query: unknown) {
      const named = query as { query?: { queryName?: string }; queryName?: string };
      const view: { name: string; listener?: Listener } = { name: named.query?.queryName ?? named.queryName ?? "" };
      sync.views.push(view);
      return {
        addListener: /** Attach the production hook's listener to this view. */ (listener: Listener) => {
          view.listener = listener;
          return /** Detach the listener. */ () => { view.listener = undefined; };
        },
        destroy: /** Release the fake view. */ () => { view.listener = undefined; },
      };
    }
    /** Release the fake client when the provider unmounts. */
    close() { return Promise.resolve(); }
  },
}));

afterEach(/** Release mounted hooks and timer/global state between tests. */ () => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  sync.views.length = 0;
});

it("hands a connected stalled Zero page to REST at the deadline and resumes live data", /** Check the deadline and live recovery. */ async () => {
  vi.useFakeTimers();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const definitionId = "00000000-0000-4000-8000-000000000001";
  const fetchMock = vi.fn(/** Serve real token and list HTTP boundaries. */ async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path === "/api/ge/sync/token") return Response.json({ token: syncJwt("sync-jwt", "alice") });
    if (path === "/api/ge/dataset-pipelines?limit=50&offset=0") return Response.json({ items: [{
      definition_id: definitionId, catalog_dataset_id: "REST catalog", manifest_path: "dataset.toml", source_id: "fixture/source",
      source_revision: "a".repeat(40), family: "fixture", readiness: "runnable", task_count: 1,
      adapter_name: "adapter", adapter_version: "1", mapping_digest: `sha256:${"a".repeat(64)}`,
      catalog_digest: `sha256:${"b".repeat(64)}`, blocked_reasons: [], active: true, observed_at: "2026-12-02T00:00:00Z",
    }], total: 1, limit: 50, offset: 0 });
    throw new Error(`Unexpected HTTP read: ${path}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  /** Mount both production providers around the production data hook. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}><ZeroReadProvider>{children}</ZeroReadProvider></QueryClientProvider>;
  }
  const hook = renderHook(/** Read the catalog through the real hook. */ () => useDatasetPipelineDefinitions("alice", { limit: 50, offset: 0 }, true), { wrapper: Wrapper });
  await act(/** Advance the test clock. */ async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(sync.views.map(/** Identify the actual named queries. */ view => view.name)).toEqual([
    "datasetPipelines.definitionCount", "datasetPipelines.definitions",
  ]);
  expect(hook.result.current.isLoading).toBe(true);
  expect(hook.result.current.data).toBeUndefined();
  expect(fetchMock).toHaveBeenCalledTimes(1);
  expect(fetchMock).toHaveBeenCalledWith("/api/ge/sync/token", expect.objectContaining({ method: "POST" }));
  await act(/** Advance the test clock. */ async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 1); });
  expect(fetchMock).toHaveBeenCalledTimes(1);
  await act(/** Advance the test clock. */ async () => { await vi.advanceTimersByTimeAsync(1); });
  await act(/** Advance the test clock. */ async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(fetchMock).toHaveBeenCalledWith("/api/ge/dataset-pipelines?limit=50&offset=0", expect.objectContaining({ method: "GET" }));
  expect(hook.result.current.data).toMatchObject({ total: 1, limit: 50, offset: 0, items: [{ catalogDatasetId: "REST catalog" }] });
  const liveDefinition = {
    definitionId, catalogDatasetId: "Live catalog", manifestPath: "dataset.toml", sourceId: "fixture/source",
    sourceRevision: "a".repeat(40), family: "fixture", readiness: "runnable", taskCount: 2, adapterName: "adapter",
    adapterVersion: "1", mappingDigest: `sha256:${"a".repeat(64)}`, catalogDigest: `sha256:${"b".repeat(64)}`,
    blockedReasons: [], active: true, observedAt: Date.parse("2026-12-02T00:00:00Z"),
  };
  act(/** Deliver replica results. */ () => {
    sync.views[0].listener?.(1, "complete");
    sync.views[1].listener?.([liveDefinition], "complete");
  });
  expect(hook.result.current.data).toMatchObject({ items: [{ catalogDatasetId: "Live catalog", taskCount: 2 }] });
  expect(hook.result.current.isLoading).toBe(false);
  act(/** Deliver replica results. */ () => sync.views[1].listener?.([{ ...liveDefinition, taskCount: 3 }], "complete"));
  expect(hook.result.current.data).toMatchObject({ items: [{ catalogDatasetId: "Live catalog", taskCount: 3 }] });
  expect(fetchMock).toHaveBeenCalledTimes(2);
  hook.unmount();
  client.clear();
});
