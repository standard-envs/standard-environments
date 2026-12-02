import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { expect, it, vi } from "vitest";

import * as api from "./dataset-pipeline-client";
import { useDatasetPipelineDefinitions, useDatasetPipelineRuns } from "./dataset-pipeline-hooks";

const replica = vi.hoisted(/** Hold the current replicated pages. */ () => ({
  definitions: { items: [{ definitionId: "00000000-0000-4000-8000-000000000001", catalogDatasetId: "Alpha",
    manifestPath: "alpha/dataset.toml", sourceId: "alpha", sourceRevision: "abc", family: "alpha", readiness: "runnable",
    taskCount: 1, adapterName: "adapter", adapterVersion: "1", mappingDigest: `sha256:${"a".repeat(64)}`,
    catalogDigest: `sha256:${"b".repeat(64)}`, blockedReasons: [], active: true, observedAt: "2026-12-02T00:00:00Z" }],
  total: 1, limit: 50, offset: 0 },
  runs: { items: [{ runId: "00000000-0000-4000-8000-000000000002", definitionId: "00000000-0000-4000-8000-000000000001",
    workflowId: null, status: "running", stage: "prepare", requestedBy: "dev-admin", forceAdd: false,
    conversionIdentity: `sha256:${"c".repeat(64)}`, manifestDigest: null, publicationDatasetId: null,
    taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null, dedupRatio: null,
    walkSeconds: null, uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null,
    createdAt: "2026-12-02T00:00:00Z", startedAt: null, finishedAt: null }], total: 1, limit: 25, offset: 0 },
}));
vi.mock("@/lib/zero-reads", /** Supply complete Zero answers. */ () => ({
  useZeroDatasetPipelineDefinitions: /** Return the current definitions page. */ () => replica.definitions,
  useZeroDatasetPipelineRuns: /** Return the current runs page. */ () => replica.runs,
}));

it("reads both pages from Zero and reflects run writes without REST", /** Published rows stay live. */ () => {
  const definitions = vi.spyOn(api, "fetchDatasetPipelineDefinitions").mockReturnValue(new Promise(() => undefined));
  const runs = vi.spyOn(api, "fetchDatasetPipelineRuns").mockReturnValue(new Promise(() => undefined));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Provide an isolated query client. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  const hook = renderHook(/** Read both current pages. */ () => ({
    definitions: useDatasetPipelineDefinitions("dev-admin", { limit: 50, offset: 0 }, true),
    runs: useDatasetPipelineRuns("dev-admin", { limit: 25, offset: 0 }, true),
  }), { wrapper: Wrapper });
  expect(hook.result.current.definitions.data).toMatchObject({ total: 1, items: [{ catalogDatasetId: "Alpha" }] });
  expect(hook.result.current.runs.data).toMatchObject({ total: 1, items: [{ status: "running" }] });
  replica.runs = { ...replica.runs, items: [{ ...replica.runs.items[0]!, status: "succeeded" }] };
  hook.rerender();
  expect(hook.result.current.runs.data?.items[0]?.status).toBe("succeeded");
  expect(definitions).not.toHaveBeenCalled();
  expect(runs).not.toHaveBeenCalled();
});
