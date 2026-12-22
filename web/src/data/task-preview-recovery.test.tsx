import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { ZeroReadProvider } from "@/lib/zero-reads";
import { listenerOf, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";
import * as authoring from "./authoring-client";
import * as dataset from "./dataset-client";
import * as fixtures from "./fixtures";
import { useWorkspace } from "./hooks";
import { taskPreviewQuery } from "./task-preview-query";

vi.mock("@/lib/identity", async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("@/lib/zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("@/lib/zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("@/lib/zero-reads.test-support")).zeroModule);

const taskId = "00000000-0000-4000-8000-000000000001";
const original = "sha256:" + "a".repeat(64);
const archiveDigest = "sha256:" + "b".repeat(64);
const changed = "sha256:" + "c".repeat(64);
const intents = { openTrial: vi.fn(), openCriterion: vi.fn() };

afterEach(() => { cleanup(); resetSync(); vi.restoreAllMocks(); });

/** Only the authenticated preview carries the viewer's run capability. */
function preview(canRun: boolean, digest = original) {
  return { task: { ...fixtures.task, id: taskId, digest, archiveDigest, canRun }, criteria: fixtures.criteria };
}

/** Use the same immutable content when access alone changes. */
function row(sourceDigest = original) {
  return { sourceRevision: sourceDigest === original ? "r1" : "r2", sourceDigest, archiveDigest, projectorVersion: 1, state: "ready" };
}

/** Start with a readable workspace and a complete task display on the real listener. */
async function openPreview() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("local"), expires_at: 9999999999, permissions_generation: 4 })));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const read = vi.spyOn(authoring, "loadTaskPreviewWorkspace").mockResolvedValueOnce(preview(true));
  vi.spyOn(dataset, "fetchTaskRuns").mockResolvedValue({ items: [] });
  /** Keep the query cache mounted across listener changes. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}><ZeroReadProvider>{children}</ZeroReadProvider></QueryClientProvider>;
  }
  const hook = renderHook((user) => useWorkspace(taskId, undefined, intents, user), { initialProps: "alice", wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.resources.task?.canRun).toBe(true));
  const emit = await waitFor(() => listenerOf({ taskId }));
  await act(async () => emit(row(), "complete"));
  expect(read).toHaveBeenCalledTimes(1);
  return { ...hook, emit, read, client };
}

it.each([original, changed])("requires new capabilities on complete recovery after a denied preview (%s)", async (digest) => {
  const { result, emit, read } = await openPreview();
  let finish!: (answer: ReturnType<typeof preview>) => void;
  read.mockRejectedValueOnce(new authoring.AuthoringRequestError("Task workspace unavailable (404).", 404))
    .mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
  act(() => emit(undefined, "complete"));
  await waitFor(() => expect(result.current.error?.message).toContain("404"));
  await act(async () => emit(row(), "cached"));
  expect(read).toHaveBeenCalledTimes(2);
  expect(result.current.resources.task).toBeUndefined();
  await act(async () => emit(row(digest), "complete"));
  expect(result.current.resources.task).toBeUndefined();
  expect(result.current.resources.criteria).toBeUndefined();
  expect(read).toHaveBeenCalledTimes(3);
  await act(async () => finish(preview(false, digest)));
  await waitFor(() => expect(result.current.resources.task?.canRun).toBe(false));
  expect(result.current.resources.task?.digest).toBe(digest);
  expect(result.current.resources.criteria).toEqual(fixtures.criteria);
  expect(result.current.error).toBeNull();
  expect(read).toHaveBeenCalledTimes(3);
});

it("retires reads started before withdrawal and during the gap even if both finish late", async () => {
  const { result, client, emit, read } = await openPreview();
  let earlier!: (answer: ReturnType<typeof preview>) => void;
  let gap!: (answer: ReturnType<typeof preview>) => void;
  read.mockImplementationOnce(() => new Promise((resolve) => { earlier = resolve; }))
    .mockImplementationOnce(() => new Promise((resolve) => { gap = resolve; }))
    .mockResolvedValueOnce(preview(false));
  const key = taskPreviewQuery(taskId, "alice").queryKey;
  void client.invalidateQueries({ queryKey: key });
  expect(read).toHaveBeenCalledTimes(2);
  await act(async () => emit(undefined, "complete"));
  expect(result.current.resources.task).toBeUndefined();
  expect(read).toHaveBeenCalledTimes(3);
  await act(async () => emit(row(), "complete"));
  expect(read).toHaveBeenCalledTimes(4);
  await waitFor(() => expect(result.current.resources.task?.canRun).toBe(false));
  await act(async () => { earlier(preview(true)); gap(preview(true)); });
  expect(client.getQueryData(key)?.task.canRun).toBe(false);
  expect(result.current.resources.task?.canRun).toBe(false);
  expect(read).toHaveBeenCalledTimes(4);
});

it("keeps a successful fallback when the same task returns without another change", async () => {
  const { result, emit, read } = await openPreview();
  read.mockResolvedValueOnce(preview(false));
  await act(async () => emit(undefined, "complete"));
  await waitFor(() => expect(result.current.resources.task?.canRun).toBe(false));
  await act(async () => emit(row(), "complete"));
  expect(result.current.resources.task?.canRun).toBe(false);
  expect(read).toHaveBeenCalledTimes(2);
});

it("does not reuse an initially authorized fallback after a later refusal", async () => {
  const { result, emit, read, client } = await openPreview();
  read.mockResolvedValueOnce(preview(true)).mockRejectedValueOnce(new authoring.AuthoringRequestError("404", 404)).mockResolvedValueOnce(preview(false));
  await act(async () => emit(undefined, "complete"));
  await waitFor(() => expect(result.current.resources.task?.canRun).toBe(true));
  await act(async () => client.invalidateQueries({ queryKey: taskPreviewQuery(taskId, "alice").queryKey }));
  await waitFor(() => expect(result.current.error?.message).toBe("404"));
  await act(async () => emit(row(), "complete"));
  expect(read).toHaveBeenCalledTimes(4);
  await waitFor(() => expect(result.current.resources.task?.canRun).toBe(false));
  expect(result.current.error).toBeNull();
});

it("leaves a second viewer's fresh preview intact across withdrawal", async () => {
  const { result, client, emit, read, rerender } = await openPreview();
  client.setQueryData(taskPreviewQuery(taskId, "bob").queryKey, preview(false));
  read.mockRejectedValueOnce(new authoring.AuthoringRequestError("404", 404));
  await act(async () => emit(undefined, "complete"));
  await waitFor(() => expect(result.current.error?.message).toBe("404"));
  sync.userId = "bob";
  await act(async () => rerender("bob"));
  await waitFor(() => expect(result.current.resources.task?.canRun).toBe(false));
  expect(result.current.error).toBeNull();
  expect(read).toHaveBeenCalledTimes(2);
});
