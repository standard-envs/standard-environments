import { QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "@/lib/zero-connection";
import { createQueryClient } from "@/lib/query-client";
import * as api from "./dataset-pipeline-client";
import { useDatasetPipelineDefinitions, useDatasetPipelineRuns } from "./dataset-pipeline-hooks";

const replica = vi.hoisted(/** Supply successive replica answers to the production hook. */ () => ({ page: undefined as unknown }));
vi.mock("@/lib/zero-reads", /** Control the transport while retaining the production query client. */ () => ({
  useZeroDatasetPipelineDefinitions: /** Return the selected replica answer. */ () => replica.page,
  useZeroDatasetPipelineRuns: /** Return the selected replica answer. */ () => replica.page,
}));
afterEach(/** Dispose rendered hooks and mocked fetches. */ () => { cleanup(); vi.restoreAllMocks(); });

it("refreshes a cached REST catalog after a live catalog loses Zero", /** REST must not return to its older cached page. */ async () => {
  const page = { limit: 50, offset: 0 };
  const definition = { definitionId: "00000000-0000-4000-8000-000000000001", manifestPath: "dataset.toml",
    sourceId: "fixture/source", sourceRevision: "a".repeat(40), family: "fixture", readiness: "runnable",
    taskCount: 1, adapterName: "adapter", adapterVersion: "1", mappingDigest: `sha256:${"a".repeat(64)}`,
    catalogDigest: `sha256:${"b".repeat(64)}`, blockedReasons: [], active: true, observedAt: "2026-12-02T00:00:00Z" };
  const old = { items: [{ ...definition, catalogDatasetId: "old" }], total: 1, ...page };
  const fresh = { items: [{ ...definition, catalogDatasetId: "fresh" }], total: 1, ...page };
  const read = vi.spyOn(api, "fetchDatasetPipelineDefinitions")
    .mockResolvedValueOnce(old)
    .mockResolvedValue(fresh);
  const client = createQueryClient();
  /** Provide the application's query defaults. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  replica.page = ZERO_PENDING;
  const hook = renderHook(/** Read the current catalog page. */ () => useDatasetPipelineDefinitions("alice", page, true), { wrapper: Wrapper });
  replica.page = undefined;
  hook.rerender();
  await waitFor(/** The first stalled Zero read falls back to REST. */ () => expect(hook.result.current.data?.items[0]?.catalogDatasetId).toBe("old"));
  replica.page = fresh;
  hook.rerender();
  expect(hook.result.current.data?.items[0]?.catalogDatasetId).toBe("fresh");
  replica.page = undefined;
  hook.rerender();
  await waitFor(/** Losing Zero must fetch again rather than reuse the cached old page. */ () => expect(read).toHaveBeenCalledTimes(2));
  await waitFor(/** The REST page catches up with the catalog. */ () => expect(hook.result.current.data?.items[0]?.catalogDatasetId).toBe("fresh"));
  client.clear();
});

it("refreshes a cached REST run after a live run loses Zero", /** Runs can advance while their REST query is disabled too. */ async () => {
  const page = { limit: 25, offset: 0 };
  const run = { runId: "00000000-0000-4000-8000-000000000002", definitionId: "00000000-0000-4000-8000-000000000001",
    workflowId: null, stage: "prepare" as const, requestedBy: "alice", forceAdd: false,
    conversionIdentity: `sha256:${"c".repeat(64)}`, manifestDigest: null, publicationDatasetId: null,
    taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null, dedupRatio: null,
    walkSeconds: null, uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null,
    createdAt: "2026-12-02T00:00:00Z", startedAt: null, finishedAt: null };
  const old = { items: [{ ...run, status: "running" as const }], total: 1, ...page };
  const fresh = { items: [{ ...run, status: "succeeded" as const }], total: 1, ...page };
  const read = vi.spyOn(api, "fetchDatasetPipelineRuns").mockResolvedValueOnce(old).mockResolvedValue(fresh);
  const client = createQueryClient();
  /** Provide the application's query defaults. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  replica.page = ZERO_PENDING;
  const hook = renderHook(/** Read the current run page. */ () => useDatasetPipelineRuns("alice", page, true), { wrapper: Wrapper });
  replica.page = undefined;
  hook.rerender();
  await waitFor(/** The first stalled Zero read falls back to REST. */ () => expect(hook.result.current.data?.items[0]?.status).toBe("running"));
  replica.page = fresh;
  hook.rerender();
  expect(hook.result.current.data?.items[0]?.status).toBe("succeeded");
  replica.page = undefined;
  hook.rerender();
  await waitFor(/** Losing Zero must fetch the run again. */ () => expect(read).toHaveBeenCalledTimes(2));
  await waitFor(/** REST catches up with the live run. */ () => expect(hook.result.current.data?.items[0]?.status).toBe("succeeded"));
  client.clear();
});
