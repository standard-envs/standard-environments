import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import * as authoringApi from "./authoring-client";
import * as datasetApi from "./dataset-client";
import * as fixtures from "./fixtures";
import { useWorkspace } from "./hooks";
import { taskPreviewQuery } from "./task-preview-query";

const replica = vi.hoisted(() => ({ row: undefined as unknown }));
vi.mock("@/lib/zero-reads", () => ({ useZeroTaskDisplay: () => replica.row, useZeroTrialDisplay: () => undefined }));
const TASK = "00000000-0000-4000-8000-000000000001";
const OTHER_TASK = "00000000-0000-4000-8000-000000000002";
const USER = "alice";
const ARCHIVE = "sha256:archive";
const intents = { openTrial: vi.fn(), openCriterion: vi.fn() };

afterEach(() => { replica.row = undefined; });

/** Keep REST and replica fixtures on the same immutable content identity. */
function workspace(taskId = TASK, digest = fixtures.task.digest, archiveDigest = ARCHIVE) {
  return { task: { ...fixtures.task, id: taskId, digest, archiveDigest }, criteria: fixtures.criteria };
}

/** Supply one identity-scoped cache and the task's unrelated empty run list. */
function browserCache() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  vi.spyOn(datasetApi, "fetchTaskRuns").mockResolvedValue({ items: [] });
  /** Keep observers on the cache populated by route intent prefetch. */
  function Wrapper({ children }: { children: ReactNode }) { return <QueryClientProvider client={client}>{children}</QueryClientProvider>; }
  return { client, Wrapper };
}

/** Publish the content fields carried by a production task display row. */
function display(sourceRevision: string, sourceDigest = fixtures.task.digest, archiveDigest = ARCHIVE) {
  return { sourceRevision, sourceDigest, archiveDigest, projectorVersion: 1, state: "ready" };
}

it("keeps a fresh prefetched workspace when the first replica revision matches its source", async () => {
  const { client, Wrapper } = browserCache();
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue(workspace());
  await client.prefetchQuery(taskPreviewQuery(TASK, USER));
  const hook = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.resources.task?.id).toBe(TASK));
  replica.row = display("r1");
  await act(async () => { hook.rerender(); });
  expect(read).toHaveBeenCalledTimes(1);
  hook.unmount();
  client.clear();
});

it("waits for the initial REST read before accepting its matching first replica revision", async () => {
  const { client, Wrapper } = browserCache();
  let finish!: (value: ReturnType<typeof workspace>) => void;
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  replica.row = display("r1");
  const hook = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  await act(async () => { finish(workspace()); });
  await waitFor(() => expect(hook.result.current.resources.task?.id).toBe(TASK));
  expect(read).toHaveBeenCalledTimes(1);
  hook.unmount();
  client.clear();
});

it.each(["digest", "archiveDigest"])("reauthorizes a fresh cached workspace when the first replica row has a different %s", async (field) => {
  const { client, Wrapper } = browserCache();
  client.setQueryData(taskPreviewQuery(TASK, USER).queryKey, workspace());
  const fresh = { ...workspace(), task: { ...workspace().task, [field]: "sha256:new", instruction: "CURRENT CONTENT" } };
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue(fresh);
  replica.row = display("r2", fresh.task.digest, fresh.task.archiveDigest);
  const hook = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.resources.task?.instruction).toBe("CURRENT CONTENT"));
  expect(read).toHaveBeenCalledTimes(1);
  hook.unmount();
  client.clear();
});

it("refreshes later revision changes once even when the source digests are unchanged", async () => {
  const { client, Wrapper } = browserCache();
  client.setQueryData(taskPreviewQuery(TASK, USER).queryKey, workspace());
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue(workspace());
  replica.row = display("r1");
  const hook = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  await act(async () => {});
  expect(read).not.toHaveBeenCalled();
  replica.row = display("r2");
  await act(async () => { hook.rerender(); });
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
  await act(async () => { hook.rerender(); });
  expect(read).toHaveBeenCalledTimes(1);
  hook.unmount();
  client.clear();
});

it.each(["task", "user"])("checks cached content again when the %s changes with the same replica revision", async (changed) => {
  const { client, Wrapper } = browserCache();
  const nextTask = changed === "task" ? OTHER_TASK : TASK;
  const nextUser = changed === "user" ? "bob" : USER;
  client.setQueryData(taskPreviewQuery(TASK, USER).queryKey, workspace());
  client.setQueryData(taskPreviewQuery(nextTask, nextUser).queryKey, workspace(nextTask, "sha256:old"));
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue(workspace(nextTask));
  replica.row = display("r1");
  const hook = renderHook(({ taskId, userId }) => useWorkspace(taskId, undefined, intents, userId), { initialProps: { taskId: TASK, userId: USER }, wrapper: Wrapper });
  await act(async () => {});
  expect(read).not.toHaveBeenCalled();
  await act(async () => { hook.rerender({ taskId: nextTask, userId: nextUser }); });
  await waitFor(() => expect(hook.result.current.resources.task?.digest).toBe(fixtures.task.digest));
  expect(read).toHaveBeenCalledTimes(1);
  hook.unmount();
  client.clear();
});

it("keeps ordinary preview resources while reporting a transient refresh error", async () => {
  const { client, Wrapper } = browserCache();
  client.setQueryData(taskPreviewQuery(TASK, USER).queryKey, workspace());
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockRejectedValueOnce(new Error("offline"));
  const { result } = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  await act(async () => client.invalidateQueries({ queryKey: taskPreviewQuery(TASK, USER).queryKey }));
  await waitFor(() => expect(result.current.error?.message).toBe("offline"));
  expect(result.current.resources.task?.id).toBe(TASK);
  expect(result.current.resources.criteria).toEqual(fixtures.criteria);
});

it("uses one pending preview for the first row when the provider was already revoked at mount", async () => {
  const { Wrapper } = browserCache();
  let finish!: (value: ReturnType<typeof workspace>) => void;
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  replica.row = { zeroReadRevokedAt: Date.now() };
  const hook = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  await waitFor(() => expect(read).toHaveBeenCalled());
  replica.row = display("r1");
  await act(async () => hook.rerender());
  await act(async () => finish(workspace()));
  await waitFor(() => expect(hook.result.current.resources.task?.id).toBe(TASK));
  expect(read).toHaveBeenCalledTimes(1);
});

it("masks the first render of a second withdrawal even when its provider marker repeats", async () => {
  const { client, Wrapper } = browserCache();
  client.setQueryData(taskPreviewQuery(TASK, USER).queryKey, workspace());
  vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockResolvedValue(workspace());
  replica.row = display("r1");
  const seen: (string | undefined)[] = [];
  const hook = renderHook(() => {
    const current = useWorkspace(TASK, undefined, intents, USER);
    seen.push(current.resources.task?.id);
    return current;
  }, { wrapper: Wrapper });
  const marker = { zeroReadRevokedAt: Date.now() };
  replica.row = marker;
  hook.rerender();
  await waitFor(() => expect(hook.result.current.resources.task?.id).toBe(TASK));
  replica.row = display("r1");
  await act(async () => hook.rerender());
  seen.length = 0;
  replica.row = marker;
  hook.rerender();
  expect(seen[0]).toBeUndefined();
  await waitFor(() => expect(hook.result.current.resources.task?.id).toBe(TASK));
});

it("omits refetch while a revocation withdrawal is reauthorizing, even after a prior error", async () => {
  const { Wrapper } = browserCache();
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockRejectedValueOnce(new Error("offline"));
  const seenRefetch: (boolean)[] = [];
  const hook = renderHook(() => {
    const current = useWorkspace(TASK, undefined, intents, USER);
    seenRefetch.push(current.refetch !== undefined);
    return current;
  }, { wrapper: Wrapper });
  await waitFor(() => expect(hook.result.current.error?.message).toBe("offline"));
  expect(hook.result.current.refetch).toBeTypeOf("function");

  seenRefetch.length = 0;
  replica.row = { zeroReadRevokedAt: Date.now() };
  hook.rerender();
  expect(seenRefetch[0]).toBe(false);
  expect(read).toHaveBeenCalledTimes(1);
});

it("ignores manual refetch while a revocation withdrawal is reauthorizing", async () => {
  const { Wrapper } = browserCache();
  const read = vi.spyOn(authoringApi, "loadTaskPreviewWorkspace").mockImplementation(() => new Promise(() => undefined));
  replica.row = { zeroReadRevokedAt: Date.now() };
  const hook = renderHook(() => useWorkspace(TASK, undefined, intents, USER), { wrapper: Wrapper });
  expect(read).toHaveBeenCalledTimes(0);
  expect(hook.result.current.refetch).toBeUndefined();
  act(() => {
    hook.result.current.refetch?.();
  });
  expect(read).toHaveBeenCalledTimes(0);
});
