import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type PropsWithChildren } from "react";

import { usePromptFile } from "./prompt-workspaces-hooks";

import { fetchPromptFile } from "./prompt-workspaces-client";
import { BENCHMARK, DRAFT, REVISION } from "./prompt-workspaces.test-support";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** Discovery occupies one user slot while nine explicit opens request their files. */
it("loads all nine explicit file opens within shared preparation admission", async () => {
  vi.useFakeTimers();
  let active = 1;
  let peak = active;
  const rejected: string[] = [];
  const fetched: string[] = [];
  vi.stubGlobal("fetch", vi.fn<typeof fetch>(async (input) => {
    const path = String(input);
    if (active >= 2) {
      rejected.push(path);
      return new Response(JSON.stringify({ detail: "Prompt listing is busy; retry shortly" }), {
        status: 429, headers: { "Retry-After": "30" },
      });
    }
    active += 1;
    peak = Math.max(peak, active);
    fetched.push(path);
    await new Promise((resolve) => setTimeout(resolve, 2_000));
    active -= 1;
    return new Response(`# ${path}`);
  }));
  const paths = Array.from({ length: 9 }, (_, index) => `skills/review-${index}/SKILL.md`);
  const pending = Promise.allSettled(paths.map((path) => fetchPromptFile(BENCHMARK, path)));
  await vi.runAllTimersAsync();
  expect((await pending).every((result) => result.status === "fulfilled")).toBe(true);
  expect(fetched).toHaveLength(9);
  expect(rejected).toEqual([]);
  expect(peak).toBe(2);
});

/** A canceled waiting editor never starts an API request or blocks its successor. */
it("removes canceled queued reads while the active editor continues", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn<typeof fetch>(async () => {
    await new Promise((resolve) => setTimeout(resolve, 2_000));
    return new Response("content");
  });
  vi.stubGlobal("fetch", fetchMock);
  const canceled = new AbortController();
  const reads = Promise.allSettled([
    fetchPromptFile(BENCHMARK, "skills/active/SKILL.md"),
    fetchPromptFile(BENCHMARK, "skills/canceled/SKILL.md", canceled.signal),
    fetchPromptFile(BENCHMARK, "skills/next/SKILL.md"),
  ]);
  canceled.abort();
  await vi.runAllTimersAsync();
  expect((await reads).map((result) => result.status)).toEqual(["fulfilled", "rejected", "fulfilled"]);
  expect(String(fetchMock.mock.calls[1]?.[0])).toContain("skills/next/SKILL.md");
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

/** Other tabs can consume admission even when this tab queues file requests. */
it("honors Retry-After before retrying once and preserves retained identity", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response(JSON.stringify({ detail: "busy" }), {
      status: 429, headers: { "Retry-After": "30" },
    }))
    .mockResolvedValueOnce(new Response("retained text"));
  vi.stubGlobal("fetch", fetchMock);
  const client = new QueryClient({ defaultOptions: { queries: { retry: 1 } } });
  const { result } = renderHook(() => usePromptFile("viewer", BENCHMARK, "old/instruction.md", { draftId: DRAFT, revisionId: REVISION }), {
    wrapper: ({ children }: PropsWithChildren) => createElement(QueryClientProvider, { client }, children),
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
  expect(fetchMock).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); await vi.advanceTimersByTimeAsync(1); });
  expect(result.current.data).toBe("retained text");
  expect(fetchMock).toHaveBeenCalledTimes(2);
  for (const [, init] of fetchMock.mock.calls) {
    expect(new Headers(init?.headers).get("X-Prompt-Draft-Id")).toBe(DRAFT);
    expect(new Headers(init?.headers).get("X-Prompt-Revision-Id")).toBe(REVISION);
  }
});

/** Canceling an active fetch releases the next queued reader. */
it("releases admission after active cancellation", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn<typeof fetch>(async (_input, init) => {
    if (fetchMock.mock.calls.length > 1) return new Response("next");
    return new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => reject(init.signal?.reason), { once: true });
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  const canceled = new AbortController();
  const reads = Promise.allSettled([
    fetchPromptFile(BENCHMARK, "skills/canceled/SKILL.md", canceled.signal),
    fetchPromptFile(BENCHMARK, "skills/next/SKILL.md"),
  ]);
  await vi.advanceTimersByTimeAsync(0);
  canceled.abort();
  await vi.runAllTimersAsync();
  expect((await reads).map((result) => result.status)).toEqual(["rejected", "fulfilled"]);
  expect(fetchMock).toHaveBeenCalledTimes(2);
});

/** An admission refusal cannot strand later files or retry outside query policy. */
it("surfaces admission failures and advances the queue", async () => {
  vi.useFakeTimers();
  const fetchMock = vi.fn<typeof fetch>()
    .mockResolvedValueOnce(new Response("{}", { status: 429, headers: { "Retry-After": "30" } }))
    .mockResolvedValueOnce(new Response("next"));
  vi.stubGlobal("fetch", fetchMock);
  const reads = Promise.allSettled([
    fetchPromptFile(BENCHMARK, "skills/busy/SKILL.md"),
    fetchPromptFile(BENCHMARK, "skills/next/SKILL.md"),
  ]);
  await vi.runAllTimersAsync();
  expect((await reads).map((result) => result.status)).toEqual(["rejected", "fulfilled"]);
  expect(fetchMock).toHaveBeenCalledTimes(2);
});
