import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, useZeroDatasetPipelineDefinitions, useZeroDatasetPipelineRuns } from "./zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", /** Use the shared test identity. */ async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", /** Use the shared test schema. */ async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("@rocicorp/zero", /** Use the shared fake replica. */ async () => (await import("./zero-reads.test-support")).zeroModule);
vi.mock("../../../services/zero/src/queries", /** Capture named pipeline queries. */ async () => ({ queries: {
  ...(await import("./zero-reads.test-support")).queriesModule.queries,
  datasetPipelines: {
    definitionCount: /** Name the scalar definition query. */ () => ({ kind: "definitionCount" }),
    runCount: /** Name the scalar run query. */ () => ({ kind: "runCount" }),
    definitions: /** Record the bounded definition window. */ (args: unknown) => ({ kind: "definitions", args }),
    runs: /** Record the bounded run window. */ (args: unknown) => ({ kind: "runs", args }),
  },
} }));

afterEach(resetSync);
/** Mount the production provider around a hook. */
function Wrapper({ children }: { children: ReactNode }) { return <ZeroReadProvider>{children}</ZeroReadProvider>; }
/** Prepare an immediately authenticated replica. */
function prepare() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Mint a test sync token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
}
/** A stable UUID for a synthetic pipeline row. */
const id = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
/** A definition boundary with its timestamp in the replica's native format. */
const definition = (n: number) => ({ definitionId: id(n), catalogDatasetId: `Dataset ${n}`, manifestPath: "dataset.toml",
  sourceId: "source", sourceRevision: "rev", family: "fixture", readiness: "runnable", taskCount: 1, adapterName: "adapter",
  adapterVersion: "1", mappingDigest: `sha256:${"a".repeat(64)}`, catalogDigest: `sha256:${"b".repeat(64)}`,
  active: true, observedAt: 1000, blockedReasons: [] });

it("waits for both server-complete answers, accepts empty, and converts timestamps", /** A complete count and window allow empty results and converted timestamps. */ async () => {
  prepare();
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineDefinitions({ limit: 50, offset: 0 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  expect(hook.result.current).toBe(ZERO_PENDING);
  act(/** Deliver a replica event. */ () => sync.listeners[0](1, "complete"));
  act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(1)], "unknown"));
  expect(hook.result.current).toBe(ZERO_PENDING);
  act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(1)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 1, limit: 50, offset: 0, items: [{ definitionId: id(1), observedAt: "1970-01-01T00:00:01.000Z" }] });
  act(/** Deliver a replica event. */ () => { sync.listeners[0](0, "complete"); sync.listeners[1]([], "complete"); });
  expect(hook.result.current).toEqual({ items: [], total: 0, limit: 50, offset: 0 });
});

it("discovers a nonzero page with bounded windows and follows a changed preceding boundary at equal count", /** A changed prefix moves the page even when the count is unchanged. */ async () => {
  prepare();
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineDefinitions({ limit: 2, offset: 2 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  act(/** Deliver a replica event. */ () => { sync.listeners[0](5, "complete"); sync.listeners[1]([definition(1), definition(2)], "complete"); });
  expect(sync.queries[2]).toEqual({ kind: "definitions", args: { limit: 2, start: { catalogDatasetId: "Dataset 2", manifestPath: "dataset.toml", definitionId: id(2) } } });
  expect(hook.result.current).toBe(ZERO_PENDING);
  act(/** Deliver a replica event. */ () => sync.listeners[2]([definition(3), definition(4)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 5, offset: 2, items: [{ definitionId: id(3) }, { definitionId: id(4) }] });
  act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(0), definition(1)], "complete"));
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  expect(sync.queries[3]).toEqual({ kind: "definitions", args: { limit: 2, start: { catalogDatasetId: "Dataset 1", manifestPath: "dataset.toml", definitionId: id(1) } } });
  act(/** Deliver a replica event. */ () => sync.listeners[2]([definition(99)], "complete"));
  expect(hook.result.current).toMatchObject({ items: [{ definitionId: id(3) }, { definitionId: id(4) }] });
  act(/** Deliver a replica event. */ () => sync.listeners[3]([definition(2), definition(3)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 5, items: [{ definitionId: id(2) }, { definitionId: id(3) }] });
  hook.unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(4);
});

it("returns an empty later page when the live prefix shrinks below its offset", /** A catalog removal can leave the selected page past the end. */ async () => {
  prepare();
  const hook = renderHook(/** Watch the third definition window. */ () => useZeroDatasetPipelineDefinitions({ limit: 2, offset: 4 }, true), { wrapper: Wrapper });
  await waitFor(/** Both the count and prefix listeners must be attached. */ () => expect(sync.listeners).toHaveLength(2));
  act(/** First publish a full prefix and a later page. */ () => { sync.listeners[0](5, "complete"); sync.listeners[1]([definition(1), definition(2), definition(3), definition(4)], "complete"); });
  act(/** Publish the selected page. */ () => sync.listeners[2]([definition(5)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 5, items: [{ definitionId: id(5) }] });
  act(/** Remove enough rows to put the selected page past the end. */ () => { sync.listeners[0](3, "complete"); sync.listeners[1]([definition(1), definition(2), definition(3)], "complete"); });
  expect(hook.result.current).toEqual({ items: [], total: 3, limit: 2, offset: 4 });
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  act(/** Ignore a late event from the closed page. */ () => sync.listeners[2]([definition(99)], "complete"));
  expect(hook.result.current).toEqual({ items: [], total: 3, limit: 2, offset: 4 });
  expect(sync.queries).toHaveLength(3);
});

it("falls back on disconnect and waits for fresh count and window after reconnect", /** A reconnect waits for fresh count and rows before resuming. */ async () => {
  prepare();
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineRuns({ limit: 25, offset: 0 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  const run = { runId: id(1), definitionId: id(2), workflowId: null, status: "running", stage: "prepare", requestedBy: "dev-admin",
    forceAdd: false, conversionIdentity: `sha256:${"c".repeat(64)}`, manifestDigest: null, publicationDatasetId: null,
    taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null, dedupRatio: null, walkSeconds: null,
    uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null, createdAt: 1000, startedAt: null, finishedAt: null };
  act(/** Deliver a replica event. */ () => { sync.listeners[0](1, "complete"); sync.listeners[1]([run], "complete"); });
  expect(hook.result.current).toMatchObject({ items: [{ status: "running", createdAt: "1970-01-01T00:00:01.000Z",
    taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null, dedupRatio: null,
    walkSeconds: null, uploadSeconds: null }] });
  act(/** Disconnect the replica. */ () => connectTo("disconnected"));
  expect(hook.result.current).toBeUndefined();
  act(/** Reconnect the replica. */ () => connectTo("connected"));
  expect(hook.result.current).toBeUndefined();
  act(/** Deliver a replica event. */ () => { sync.listeners[2](1, "complete"); sync.listeners[3]([{ ...run, status: "succeeded" }], "complete"); });
  expect(hook.result.current).toMatchObject({ items: [{ status: "succeeded" }] });
});

it("keeps REST through a failed connect and the reconnect's incomplete count and window, until the composed page completes (STA-313)", /** REST's hold covers a page composed of two views. */ async () => {
  prepare();
  sync.connection = "connecting";
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineDefinitions({ limit: 50, offset: 0 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the client. */ () => expect(sync.options).toHaveLength(1));
  act(/** Fail the first connect. */ () => connectTo("connecting", "ConnectTimeout"));
  expect(hook.result.current).toBeUndefined();
  act(/** Connect the replica. */ () => connectTo("connected"));
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  expect(hook.result.current).toBeUndefined();
  act(/** Deliver a replica event. */ () => sync.listeners[0](1, "complete"));
  act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(1)], "unknown"));
  expect(hook.result.current).toBeUndefined();
  act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(1)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 1, items: [{ definitionId: id(1) }] });
});

it("uses one live prefix and one page at deep offsets", /** A deep page opens one prefix and one requested window. */ async () => {
  prepare();
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineDefinitions({ limit: 25, offset: 2475 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[1]).toEqual({ kind: "definitions", args: { limit: 2475, start: undefined } });
  const prefix = Array.from({ length: 2475 }, /** Build the live prefix. */ (_, index) => definition(index + 1));
  act(/** Deliver a replica event. */ () => { sync.listeners[0](2500, "complete"); sync.listeners[1](prefix, "complete"); });
  expect(sync.queries).toHaveLength(3);
  expect(sync.queries[2]).toEqual({ kind: "definitions", args: { limit: 25, start: {
    catalogDatasetId: "Dataset 2475", manifestPath: "dataset.toml", definitionId: id(2475),
  } } });
  act(/** Deliver a replica event. */ () => sync.listeners[2]([definition(2476)], "complete"));
  expect(hook.result.current).toMatchObject({ offset: 2475, total: 2500, items: [{ definitionId: id(2476) }] });
});

it("falls back after a stalled read and recovers an unchanged prefix after a partial resync", /** An unchanged boundary can complete again after a partial resync. */ async () => {
  prepare();
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineDefinitions({ limit: 2, offset: 2 }, true), { wrapper: Wrapper });
    await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
    await act(/** Advance the replica deadline. */ async () => vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS));
    expect(hook.result.current).toBeUndefined();
    act(/** Deliver a replica event. */ () => { sync.listeners[0](4, "complete"); sync.listeners[1]([definition(1), definition(2)], "complete"); });
    act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(1), definition(2)], "unknown"));
    act(/** Deliver a replica event. */ () => sync.listeners[2]([definition(3), definition(4)], "complete"));
    expect(hook.result.current).toBeUndefined();
    act(/** Deliver a replica event. */ () => sync.listeners[1]([definition(1), definition(2)], "complete"));
    expect(hook.result.current).toMatchObject({ total: 4, offset: 2, items: [{ definitionId: id(3) }, { definitionId: id(4) }] });
  } finally { vi.useRealTimers(); }
});

it("pages tied run timestamps by id and follows a live prefix boundary change", /** Tied timestamps page by id and follow changes in the prefix. */ async () => {
  prepare();
  /** Match the replica's run row shape while keeping every creation timestamp tied. */
  const run = (n: number) => ({ runId: id(n), definitionId: id(99), workflowId: `workflow-${n}`, status: "running", stage: "prepare",
    requestedBy: "dev-admin", forceAdd: false, conversionIdentity: `sha256:${"c".repeat(64)}`, manifestDigest: null,
    publicationDatasetId: null, taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null, dedupRatio: null,
    walkSeconds: null, uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null,
    createdAt: 1000, startedAt: null, finishedAt: null });
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineRuns({ limit: 2, offset: 2 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[1]).toEqual({ kind: "runs", args: { limit: 2, start: undefined } });
  act(/** Deliver a replica event. */ () => { sync.listeners[0](5, "complete"); sync.listeners[1]([run(1), run(2)], "complete"); });
  expect(sync.queries[2]).toEqual({ kind: "runs", args: { limit: 2, start: { createdAt: 1000, runId: id(2) } } });
  expect(hook.result.current).toBe(ZERO_PENDING);
  act(/** Deliver a replica event. */ () => sync.listeners[2]([run(3), run(4)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 5, limit: 2, offset: 2,
    items: [{ runId: id(3), createdAt: "1970-01-01T00:00:01.000Z" }, { runId: id(4), createdAt: "1970-01-01T00:00:01.000Z" }] });
  act(/** Deliver a replica event. */ () => sync.listeners[1]([run(0), run(1)], "complete"));
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  expect(sync.queries[3]).toEqual({ kind: "runs", args: { limit: 2, start: { createdAt: 1000, runId: id(1) } } });
  act(/** Deliver a replica event. */ () => sync.listeners[2]([run(99)], "complete"));
  expect(hook.result.current).toMatchObject({ items: [{ runId: id(3) }, { runId: id(4) }] });
  act(/** Deliver a replica event. */ () => sync.listeners[3]([run(2), run(3)], "complete"));
  expect(hook.result.current).toMatchObject({ total: 5, limit: 2, offset: 2, items: [{ runId: id(2) }, { runId: id(3) }] });
  hook.unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(4);
});

it("exposes a run status change from the existing connected view listener", /** A connected listener publishes status changes without reopening the view. */ async () => {
  prepare();
  const hook = renderHook(/** Read the requested pipeline page. */ () => useZeroDatasetPipelineRuns({ limit: 25, offset: 0 }, true), { wrapper: Wrapper });
  await waitFor(/** Wait for the materialized views. */ () => expect(sync.listeners).toHaveLength(2));
  const run = { runId: id(1), definitionId: id(2), workflowId: `dataset-publish-${id(1)}`, status: "running", stage: "prepare",
    requestedBy: "alice", forceAdd: false, conversionIdentity: `sha256:${"c".repeat(64)}`, manifestDigest: null,
    publicationDatasetId: null, taskTotal: null, failureTotal: null, logicalBytes: null, uniqueBytes: null, dedupRatio: null,
    walkSeconds: null, uploadSeconds: null, replayVerified: null, errorCode: null, errorDetail: null,
    createdAt: 1000, startedAt: 1100, finishedAt: null };
  const listener = sync.listeners[1];
  act(/** Deliver a replica event. */ () => { sync.listeners[0](1, "complete"); listener([run], "complete"); });
  expect(hook.result.current).toMatchObject({ total: 1, items: [{ runId: id(1), status: "running", stage: "prepare" }] });
  act(/** Deliver a replica event. */ () => listener([{ ...run, status: "succeeded", stage: "complete", finishedAt: 1200 }], "complete"));
  expect(hook.result.current).toMatchObject({ total: 1, items: [{ runId: id(1), status: "succeeded", stage: "complete",
    finishedAt: "1970-01-01T00:00:01.200Z" }] });
  expect(sync.connection).toBe("connected");
  expect(sync.listeners[1]).toBe(listener);
  expect(sync.queries).toHaveLength(2);
  expect(sync.options).toHaveLength(1);
  expect(sync.destroy).not.toHaveBeenCalled();
  expect(sync.close).not.toHaveBeenCalled();
});
