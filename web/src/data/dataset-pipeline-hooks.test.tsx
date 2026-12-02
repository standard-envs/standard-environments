import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type {
  DatasetCatalogSync,
  DatasetPipelineDefinition,
  DatasetPipelineRun,
  DatasetPipelineRunStatus,
  PipelinePageRequest,
} from "./dataset-pipeline-client";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { DatasetPipelineRequestError } from "./dataset-pipeline-client";
import * as api from "./dataset-pipeline-client";
import {
  useCancelDatasetPipelineRun,
  useDatasetPipelineDefinitions,
  useDatasetPipelineRuns,
  useStartDatasetPipelineRun,
  useSyncDatasetCatalog,
} from "./dataset-pipeline-hooks";

const DEFINITION_ID = "e9700fb9-eac2-54d4-ab34-377a8e744186";
const RUN_ID = "4f9d918b-f8bc-41ec-b068-0d0924275d5a";
const PAGE: PipelinePageRequest = { limit: 25, offset: 0 };

const DEFINITION: DatasetPipelineDefinition = {
  definitionId: DEFINITION_ID,
  catalogDatasetId: "agencybench",
  manifestPath: "agencybench/tasks/dataset.toml",
  sourceId: "agencybench/source",
  sourceRevision: "a".repeat(40),
  family: "agencybench",
  readiness: "runnable",
  taskCount: 14,
  adapterName: "archipelago-to-harbor",
  adapterVersion: "1",
  mappingDigest: `sha256:${"b".repeat(64)}`,
  catalogDigest: `sha256:${"d".repeat(64)}`,
  blockedReasons: [],
  active: true,
  observedAt: "2026-08-26T12:00:00Z",
};

const SYNC_REPORT: DatasetCatalogSync = {
  active: 76,
  blocked: 8,
  catalogDigest: `sha256:${"b".repeat(64)}`,
};

function run(status: DatasetPipelineRunStatus): DatasetPipelineRun {
  return {
    runId: RUN_ID,
    definitionId: DEFINITION_ID,
    workflowId: `dataset-publish-${RUN_ID}`,
    status,
    stage: ["succeeded", "failed", "cancelled"].includes(status)
      ? "complete"
      : "curate",
    requestedBy: "dev-admin",
    forceAdd: false,
    conversionIdentity: `sha256:${"f".repeat(64)}`,
    manifestDigest: null,
    publicationDatasetId: null,
    taskTotal: null,
    failureTotal: null,
    logicalBytes: null,
    uniqueBytes: null,
    dedupRatio: null,
    walkSeconds: null,
    uploadSeconds: null,
    replayVerified: null,
    errorCode: null,
    errorDetail: null,
    createdAt: "2026-08-26T12:00:00Z",
    startedAt: "2026-08-26T12:00:01Z",
    finishedAt: null,
  };
}

function runPage(status: DatasetPipelineRunStatus) {
  return { items: [run(status)], total: 1, ...PAGE };
}

function wrapper() {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity, staleTime: 0 },
      mutations: { retry: false },
    },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, Wrapper };
}

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("dataset pipeline hooks", () => {
  it("does not fetch pipeline pages when disabled", () => {
    const definitions = vi.spyOn(api, "fetchDatasetPipelineDefinitions");
    const runs = vi.spyOn(api, "fetchDatasetPipelineRuns");
    const { Wrapper } = wrapper();

    renderHook(
      () => {
        useDatasetPipelineDefinitions("dev-contributor", PAGE, false);
        useDatasetPipelineRuns("dev-contributor", PAGE, false);
      },
      { wrapper: Wrapper },
    );

    expect(definitions).not.toHaveBeenCalled();
    expect(runs).not.toHaveBeenCalled();
  });

  it("re-reads runs on a pipelines change, never on a timer", async () => {
    vi.useFakeTimers();
    installFakeEventSource();
    const runs = vi
      .spyOn(api, "fetchDatasetPipelineRuns")
      .mockResolvedValueOnce(runPage("running"))
      .mockResolvedValue(runPage("succeeded"));
    const { Wrapper } = liveWrapper();

    renderHook(() => useDatasetPipelineRuns("dev-admin", PAGE, true), {
      wrapper: Wrapper,
    });

    await act(async () => vi.advanceTimersByTimeAsync(1));
    expect(runs).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(120_000));
    expect(runs).toHaveBeenCalledTimes(1);
    expect(streamSubjects()).toEqual(["pipelines"]);
    await act(async () => { emitChange(["pipelines"]); await vi.advanceTimersByTimeAsync(1); });
    expect(runs).toHaveBeenCalledTimes(2);
  });

  it("does not refresh fallback definitions for a run change", /** The shared pipelines subject signals runs, not catalog writes. */ async () => {
    vi.useFakeTimers();
    installFakeEventSource();
    const definitions = vi.spyOn(api, "fetchDatasetPipelineDefinitions").mockResolvedValue({ items: [DEFINITION], total: 1, ...PAGE });
    vi.spyOn(api, "fetchDatasetPipelineRuns").mockResolvedValue(runPage("running"));
    const { Wrapper } = liveWrapper();
    renderHook(/** Subscribe to both pipeline pages. */ () => {
      useDatasetPipelineDefinitions("dev-admin", PAGE, true);
      useDatasetPipelineRuns("dev-admin", PAGE, true);
    }, { wrapper: Wrapper });
    await act(/** Flush the initial reads. */ async () => vi.advanceTimersByTimeAsync(1));
    expect(definitions).toHaveBeenCalledTimes(1);
    await act(/** Deliver the run change. */ async () => { emitChange(["pipelines"]); await vi.advanceTimersByTimeAsync(1); });
    expect(definitions).toHaveBeenCalledTimes(1);
  });

  it("invalidates the durable pages affected by successful mutations", async () => {
    vi.spyOn(api, "syncDatasetPipelineCatalog").mockResolvedValue(SYNC_REPORT);
    vi.spyOn(api, "startDatasetPipelineRun").mockResolvedValue(run("queued"));
    vi.spyOn(api, "cancelDatasetPipelineRun").mockResolvedValue(
      run("cancel_requested"),
    );
    const { client, Wrapper } = wrapper();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const sync = renderHook(() => useSyncDatasetCatalog("dev-admin"), {
      wrapper: Wrapper,
    });
    const start = renderHook(() => useStartDatasetPipelineRun("dev-admin"), {
      wrapper: Wrapper,
    });
    const cancel = renderHook(() => useCancelDatasetPipelineRun("dev-admin"), {
      wrapper: Wrapper,
    });

    await act(async () => void (await sync.result.current.mutateAsync()));
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["dataset-pipelines", "definitions", "dev-admin"],
    });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["dataset-pipelines", "runs", "dev-admin"],
    });

    invalidate.mockClear();
    await act(
      async () => void (await start.result.current.mutateAsync(DEFINITION_ID)),
    );
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["dataset-pipelines", "runs", "dev-admin"],
    });

    invalidate.mockClear();
    await act(async () => void (await cancel.result.current.mutateAsync(RUN_ID)));
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["dataset-pipelines", "runs", "dev-admin"],
    });
  });

  it("invalidates runs when cancellation reports a terminal race", async () => {
    vi.spyOn(api, "cancelDatasetPipelineRun").mockRejectedValue(
      new DatasetPipelineRequestError(
        "pipeline run terminal",
        409,
        "pipeline_run_terminal",
      ),
    );
    const { client, Wrapper } = wrapper();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    const mounted = renderHook(
      () => useCancelDatasetPipelineRun("dev-admin"),
      { wrapper: Wrapper },
    );

    await expect(
      act(
        async () =>
          void (await mounted.result.current.mutateAsync(RUN_ID)),
      ),
    ).rejects.toMatchObject({ status: 409 });
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: ["dataset-pipelines", "runs", "dev-admin"],
    });
  });

  it("loads definitions through the enabled query", async () => {
    vi.spyOn(api, "fetchDatasetPipelineDefinitions").mockResolvedValue({
      items: [DEFINITION],
      total: 1,
      limit: 25,
      offset: 0,
    });
    const { Wrapper } = wrapper();
    const mounted = renderHook(
      () => useDatasetPipelineDefinitions("dev-admin", PAGE, true),
      { wrapper: Wrapper },
    );

    await vi.waitFor(() => expect(mounted.result.current.data).toBeDefined());
    expect(mounted.result.current.data?.items[0]).toBe(DEFINITION);
  });
});
