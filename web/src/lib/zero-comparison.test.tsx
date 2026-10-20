import type { ReactNode } from "react";
import { QueryClient, QueryClientProvider, QueryObserver } from "@tanstack/react-query";
import * as benchmarkApi from "@/data/custom-benchmarks-client";
import { customBenchmark } from "@/data/custom-benchmarks.test-support";
import { customBenchmarkKeys, useCustomBenchmark } from "@/data/custom-benchmarks-hooks";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { comparisonReplica, comparisonRow, COMPARISON_BENCHMARK } from "./zero-comparison.test-support";
import { comparisonReadResult, ZeroComparisonProvider, useZeroComparison } from "./zero-comparison";

const context = vi.hoisted(() => ({ userId: "alice", zero: undefined as unknown, invalidate: (client: { close: () => Promise<void> }) => { void client.close(); } }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: context.userId } }) }));
vi.mock("@/lib/zero-reads", () => ({ useInvalidateZeroReadClient: () => context.invalidate, useZeroReadClient: () => context.zero, zeroReadQueries: { comparisons: { page: (args: unknown) => args } } }));

/** Display the actual parsed hook output and its fallback boundary. */
function Probe({ benchmarkId = COMPARISON_BENCHMARK, candidateIds = null, groupId = null, offset = 0, enabled = true }: { benchmarkId?: string; candidateIds?: string[] | null; groupId?: string | null; offset?: number; enabled?: boolean }) {
  const value = useZeroComparison({ benchmarkId, groupId, candidateIds, offset }, enabled);
  return <output>{JSON.stringify(value)}</output>;
}
beforeEach(() => { context.userId = "alice"; context.zero = undefined; vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test"); vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 }))); });
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

it("renders ready data immediately, preserves authorized rebuilding data, and replaces streamed counts", () => {
  const replica = comparisonReplica(); context.zero = replica;
  render(<Probe />);
  expect(screen.getByRole("status")).toHaveTextContent("Synced private benchmark");
  act(() => replica.publish((args) => ({ ...comparisonRow(args), generation: 2 })));
  expect(screen.getByRole("status")).toHaveTextContent('"updating":true');
  expect(screen.getByRole("status")).toHaveTextContent("Synced private benchmark");
  act(() => replica.publish((args) => comparisonRow(args, 240, 123, 2)));
  expect(screen.getByRole("status")).toHaveTextContent('"total":123');
  expect(screen.getByRole("status")).toHaveTextContent('"n_input_tokens":240');
  expect(fetch).not.toHaveBeenCalled();
});

it.each(["removal", "disconnect"])("hides private content on %s and requires fresh fallback", async (event) => {
  const replica = comparisonReplica(); context.zero = replica;
  render(<Probe />);
  expect(screen.getByRole("status")).toHaveTextContent("Synced private benchmark");
  act(() => event === "removal" ? replica.publish(() => undefined) : replica.disconnect());
  expect(screen.getByRole("status")).not.toHaveTextContent("Synced private benchmark");
  expect(screen.getByRole("status")).toHaveTextContent('"fallbackReady":true');
  expect(screen.getByRole("status")).toHaveTextContent('"freshAfter":');
  if (event === "removal") await waitFor(() => expect(fetch).toHaveBeenCalledWith("/api/ge/sync/comparisons/renew", expect.objectContaining({ method: "POST", body: expect.stringContaining("requestKeys") })));
});

it("isolates viewers and exact viewport keys, rejects malformed rows, and bounds cold fallback", async () => {
  const replica = comparisonReplica(); context.zero = replica;
  const view = render(<Probe />);
  context.userId = "bob";
  view.rerender(<Probe />);
  expect(screen.getByRole("status")).not.toHaveTextContent("Synced private benchmark");
  context.userId = "alice";
  view.rerender(<Probe candidateIds={[]} />);
  expect(replica.requests.at(-1)?.candidateIds).toEqual([]);
  act(() => replica.publish((args) => ({ ...comparisonRow(args), requestKey: "wrong" })));
  expect(screen.getByRole("status")).not.toHaveTextContent("Synced private benchmark");
  context.zero = undefined;
  view.rerender(<Probe benchmarkId="22222222-2222-4222-8222-222222222222" />);
  expect(screen.getByRole("status")).toHaveTextContent('"fallbackReady":false');
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent('"fallbackReady":true'));
});

it("deduplicates in-flight renewal and hides ready content on an authenticated refusal", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const replica = comparisonReplica(); context.zero = replica;
    let finish!: (response: Response) => void;
    const fetcher = vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; }));
    vi.stubGlobal("fetch", fetcher);
    render(<Probe />);
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetcher).toHaveBeenCalledTimes(1);
    await act(async () => { finish(new Response(null, { status: 403 })); });
    expect(screen.getByRole("status")).not.toHaveTextContent("Synced private benchmark");
    expect(screen.getByRole("status")).toHaveTextContent('"fallbackReady":true');
    act(() => replica.publish(comparisonRow));
    expect(screen.getByRole("status")).not.toHaveTextContent("Synced private benchmark");
  } finally { vi.useRealTimers(); }
});

it("discards a disabled viewport before resubscribing to a changed replica", () => {
  const replica = comparisonReplica(); context.zero = replica;
  const view = render(<Probe />);
  expect(screen.getByRole("status")).toHaveTextContent("Synced private benchmark");
  view.rerender(<Probe enabled={false} />);
  act(() => replica.publish(() => undefined));
  view.rerender(<Probe />);
  expect(screen.getByRole("status")).not.toHaveTextContent("Synced private benchmark");
});

/** Match the header's live display and epoch-keyed background authorization read. */
function RestFallbackProbe() {
  const live = useZeroComparison({ benchmarkId: COMPARISON_BENCHMARK });
  const fallback = useCustomBenchmark(context.userId, COMPARISON_BENCHMARK, live.freshAfter);
  return <><output>{JSON.stringify(live)}</output><span>{live.document?.benchmark.name ?? fallback.data?.name ?? "waiting"}</span></>;
}

it.each(["removed", "offline replacement"])("enables fresh authorized REST after a ready provider is %s", async (transition) => {
  context.zero = comparisonReplica();
  const detail = vi.spyOn(benchmarkApi, "fetchCustomBenchmark")
    .mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValue(customBenchmark({ name: "Fresh authorized REST", benchmarkId: COMPARISON_BENCHMARK }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>);
  expect(screen.getByText("Synced private benchmark")).toBeInTheDocument();
  await waitFor(() => expect(detail).toHaveBeenCalledTimes(1));
  const replacement = comparisonReplica();
  replacement.disconnect();
  context.zero = transition === "removed" ? undefined : replacement;
  view.rerender(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>);
  expect(screen.queryByText("Synced private benchmark")).not.toBeInTheDocument();
  expect(await screen.findByText("Fresh authorized REST")).toBeInTheDocument();
  const state = JSON.parse(screen.getByRole("status").textContent ?? "{}");
  expect(state.fallbackReady).toBe(true);
  expect(Number.isFinite(state.freshAfter)).toBe(true);
  expect(state.freshAfter).toBeGreaterThan(0);
  expect(detail).toHaveBeenCalledTimes(2);
});

/** Each new loss of ready data reauthorizes REST without repeated absence changing its key. */
it.each(["row removal", "disconnect", "client removal", "offline replacement"])("advances a same-clock REST boundary on %s after ready data returns", async (event) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.spyOn(Date, "now").mockReturnValue(1000);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  try {
    const replica = comparisonReplica(); context.zero = replica;
    const detail = vi.spyOn(benchmarkApi, "fetchCustomBenchmark")
      .mockResolvedValueOnce(customBenchmark({ name: "Initial REST", benchmarkId: COMPARISON_BENCHMARK }))
      .mockResolvedValueOnce(customBenchmark({ name: "Previously authorized REST", benchmarkId: COMPARISON_BENCHMARK }))
      .mockImplementation(() => new Promise(() => {}));
    const view = render(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>);
    await waitFor(() => expect(detail).toHaveBeenCalledTimes(1));
    act(() => replica.publish(() => undefined));
    expect(await screen.findByText("Previously authorized REST")).toBeInTheDocument();
    const previous = JSON.parse(screen.getByRole("status").textContent ?? "{}").freshAfter;
    expect(previous).toBe(1000);
    act(() => replica.publish(comparisonRow));
    expect(screen.getByText("Synced private benchmark")).toBeInTheDocument();
    const replacement = comparisonReplica(); replacement.disconnect();
    /** Repeat the same loss notification without introducing another ready row or client. */
    const revoke = () => {
      if (event === "row removal") replica.publish(() => undefined);
      else if (event === "disconnect") replica.disconnect();
      else {
        context.zero = event === "client removal" ? undefined : replacement;
        view.rerender(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>);
      }
    };
    await act(async () => { revoke(); });
    expect(screen.queryByText("Previously authorized REST")).not.toBeInTheDocument();
    const boundary = JSON.parse(screen.getByRole("status").textContent ?? "{}").freshAfter;
    expect(boundary).toBeGreaterThan(previous);
    expect(Number.isFinite(boundary)).toBe(true);
    await waitFor(() => expect(detail).toHaveBeenCalledTimes(3));
    expect(client.getQueryState(customBenchmarkKeys.detail(context.userId, COMPARISON_BENCHMARK, boundary))?.fetchStatus).toBe("fetching");
    const renewals = vi.mocked(fetch).mock.calls.length;
    await act(async () => { revoke(); });
    expect(JSON.parse(screen.getByRole("status").textContent ?? "{}").freshAfter).toBe(boundary);
    expect(detail).toHaveBeenCalledTimes(3);
    expect(fetch).toHaveBeenCalledTimes(renewals);
  } finally { client.clear(); vi.useRealTimers(); }
});

/** Repeated denials cannot reuse an authorized response cached before the new refusal. */
it("requires a new REST authorization boundary for every denial after ready data returns", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.spyOn(Date, "now").mockReturnValue(1000);
  const original = context.invalidate;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  try {
    const replica = comparisonReplica(); context.zero = replica;
    const detail = vi.spyOn(benchmarkApi, "fetchCustomBenchmark")
      .mockResolvedValueOnce(customBenchmark({ name: "Initial REST", benchmarkId: COMPARISON_BENCHMARK }))
      .mockResolvedValueOnce(customBenchmark({ name: "Pre-denial REST", benchmarkId: COMPARISON_BENCHMARK }))
      .mockImplementation(() => new Promise(() => {}));
    const view = render(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>);
    // The provider removes its client before cleanup closes it and connection listeners have unsubscribed.
    const invalidate = vi.fn(() => {
      context.zero = undefined;
      view.rerender(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>);
    });
    context.invalidate = invalidate;
    await waitFor(() => expect(detail).toHaveBeenCalledTimes(1));
    act(() => replica.publish(() => undefined));
    expect(await screen.findByText("Pre-denial REST")).toBeInTheDocument();
    let boundary = JSON.parse(screen.getByRole("status").textContent ?? "{}").freshAfter;
    expect(boundary).toBe(1000);
    act(() => replica.publish(comparisonRow));
    for (let denial = 1; denial <= 2; denial++) {
      const current = context.zero;
      const calls = detail.mock.calls.length;
      vi.mocked(fetch).mockResolvedValueOnce(new Response(null, { status: 403 }));
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(invalidate).toHaveBeenLastCalledWith(current);
      const next = JSON.parse(screen.getByRole("status").textContent ?? "{}").freshAfter;
      expect(screen.queryByText("Pre-denial REST")).not.toBeInTheDocument();
      expect(next).toBeGreaterThan(boundary);
      await waitFor(() => expect(client.getQueryState(customBenchmarkKeys.detail(context.userId, COMPARISON_BENCHMARK, next))?.fetchStatus).toBe("fetching"));
      expect(detail.mock.calls.length).toBeGreaterThan(calls);
      boundary = next;
      if (denial === 1) {
        context.zero = comparisonReplica();
        await act(async () => { view.rerender(<QueryClientProvider client={client}><RestFallbackProbe /></QueryClientProvider>); });
        expect(screen.getByText("Synced private benchmark")).toBeInTheDocument();
      }
    }
  } finally { client.clear(); context.invalidate = original; vi.useRealTimers(); }
});

it("renders canonical ready rows for uppercase benchmark and group UUID routes without REST fallback", () => {
  const benchmarkId = "abcdef12-ab34-4cd5-8ef6-123456abcdef";
  const groupId = "fedcba12-ba43-4dc5-8fe6-fedcba654321";
  const replica = comparisonReplica((args) => comparisonRow({ ...args, benchmarkId: args.benchmarkId.toLowerCase() }));
  context.zero = replica;
  const view = render(<Probe benchmarkId={benchmarkId.toUpperCase()} groupId={groupId.toUpperCase()} />);
  expect(screen.getByRole("status")).toHaveTextContent("Synced private benchmark");
  expect(replica.requests).toHaveLength(1);
  expect(replica.requests[0]).toMatchObject({ benchmarkId, groupId });
  expect(fetch).not.toHaveBeenCalled();
  view.rerender(<Probe benchmarkId={benchmarkId} groupId={groupId} />);
  expect(screen.getByRole("status")).toHaveTextContent("Synced private benchmark");
  expect(replica.requests).toHaveLength(1);
});

/** Share the same default read that the detail header owns with an active descendant. */
function SharedOwner({ benchmarkId = COMPARISON_BENCHMARK, enabled = true, children }: { benchmarkId?: string; enabled?: boolean; children: ReactNode }) {
  const input = { benchmarkId };
  const value = useZeroComparison(input, enabled);
  return <ZeroComparisonProvider input={input} value={value} enabled={enabled}><output data-testid="owner">{JSON.stringify(value)}</output>{children}</ZeroComparisonProvider>;
}

it("keeps selected Metrics and another page separate from the shared default read", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    const replica = comparisonReplica(); context.zero = replica;
    const view = render(<SharedOwner><Probe /><Probe candidateIds={[]} /><Probe offset={50} /></SharedOwner>);
    expect(replica.requests).toHaveLength(3);
    expect(replica.requests.filter((args) => args.offset === 0 && args.candidateIds === null)).toHaveLength(1);
    expect(replica.requests.some((args) => args.offset === 50)).toBe(true);
    expect(replica.requests.some((args) => Array.isArray(args.candidateIds))).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetch).toHaveBeenCalledTimes(3);
    const keys = vi.mocked(fetch).mock.calls.map(([, init]) => JSON.parse(String(init?.body)).requestKeys[0]);
    expect(new Set(keys).size).toBe(3);
    view.unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetch).toHaveBeenCalledTimes(3);
  } finally { vi.useRealTimers(); }
});

it("shares removal boundaries, preserves repeated absence, and resets a changed viewer client or key", () => {
  const replica = comparisonReplica(); context.zero = replica;
  const view = render(<SharedOwner><Probe /></SharedOwner>);
  expect(replica.requests).toHaveLength(1);
  act(() => replica.publish(() => undefined));
  const removed = JSON.parse(screen.getByTestId("owner").textContent ?? "{}").freshAfter;
  expect(removed).toBeGreaterThan(0);
  expect(JSON.parse(screen.getAllByRole("status")[1].textContent ?? "{}").freshAfter).toBe(removed);
  act(() => replica.publish(() => undefined));
  expect(JSON.parse(screen.getByTestId("owner").textContent ?? "{}").freshAfter).toBe(removed);
  act(() => replica.publish(comparisonRow));
  expect(screen.getAllByRole("status").every((node) => node.textContent?.includes("Synced private benchmark"))).toBe(true);
  expect(JSON.parse(screen.getByTestId("owner").textContent ?? "{}").freshAfter).toBe(removed);
  const next = "22222222-2222-4222-8222-222222222222";
  view.rerender(<SharedOwner benchmarkId={next}><Probe benchmarkId={next} /></SharedOwner>);
  expect(replica.requests).toHaveLength(2);
  expect(JSON.parse(screen.getByTestId("owner").textContent ?? "{}").freshAfter).toBe(0);
  context.userId = "bob";
  view.rerender(<SharedOwner benchmarkId={next}><Probe benchmarkId={next} /></SharedOwner>);
  expect(screen.getAllByRole("status").every((node) => !node.textContent?.includes("Synced private benchmark"))).toBe(true);
  const replacement = comparisonReplica((args) => comparisonRow(args, 240, 123, 2, "bob"));
  context.zero = replacement;
  view.rerender(<SharedOwner benchmarkId={next}><Probe benchmarkId={next} /></SharedOwner>);
  expect(replacement.requests).toHaveLength(1);
  expect(screen.getAllByRole("status").every((node) => node.textContent?.includes('"n_input_tokens":240'))).toBe(true);
});

/** Definitive refusal stops the old client even when provider teardown has not completed. */
it("stops renewing a denied comparison while its provider remains mounted", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const original = context.invalidate;
  context.invalidate = vi.fn();
  try {
    context.zero = comparisonReplica();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 403 })));
    render(<Probe />);
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(fetch).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(180_000); });
    expect(fetch).toHaveBeenCalledTimes(1);
  } finally { context.invalidate = original; vi.useRealTimers(); }
});

/** Real observer results expose every dependent flag affected by a display overlay. */
it("normalizes REST error and placeholder flags when displaying a replica or fresh pending result", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["overlay"], "old REST");
  const failed = new QueryObserver(client, { queryKey: ["overlay"], queryFn: async () => { throw new Error("REST unavailable"); } });
  await failed.refetch();
  expect(failed.getCurrentResult().isRefetchError).toBe(true);
  const ready = comparisonReadResult(failed.getCurrentResult(), "live replica", 0, true, 123);
  expect(ready).toMatchObject({ status: "success", error: null, isRefetchError: false, isLoadingError: false,
    isPending: false, isInitialLoading: false, isLoading: false, isFetching: true, isRefetching: true, fetchStatus: "fetching", dataUpdatedAt: 123 });
  const placeholder = new QueryObserver(client, { queryKey: ["placeholder"], queryFn: () => new Promise<string>(() => {}), placeholderData: "private REST" });
  const unsubscribe = placeholder.subscribe(() => {});
  expect(placeholder.getCurrentResult()).toMatchObject({ isPlaceholderData: true, isRefetching: true });
  expect(comparisonReadResult(placeholder.getCurrentResult(), undefined, 1)).toMatchObject({ data: undefined, status: "pending",
    isPending: true, isPlaceholderData: false, isInitialLoading: true, isLoading: true, isRefetching: false, isLoadingError: false, isRefetchError: false });
  unsubscribe(); client.clear();
});

/** Unavailable metadata refreshes REST without rendering documents or trusting an unpublished ready version. */
it("exposes only authorized source versions for unavailable comparisons and published ready documents", () => {
  const replica = comparisonReplica((args) => ({ ...comparisonRow(args), state: "unavailable", document: null }));
  context.zero = replica;
  render(<Probe />);
  expect(screen.getByRole("status")).toHaveTextContent('"sourceVersion":1');
  expect(screen.getByRole("status")).toHaveTextContent('"fallbackReady":true');
  expect(screen.getByRole("status")).not.toHaveTextContent("document");
  act(() => replica.publish((args) => ({ ...comparisonRow(args), sourceVersion: 2, generation: 2 })));
  expect(screen.getByRole("status")).toHaveTextContent('"sourceVersion":1');
  act(() => replica.publish((args) => ({ ...comparisonRow(args), state: "unavailable" })));
  expect(screen.getByRole("status")).not.toHaveTextContent("sourceVersion");
  act(() => replica.publish((args) => ({ ...comparisonRow(args), userId: "bob", state: "unavailable", document: null })));
  expect(screen.getByRole("status")).not.toHaveTextContent("sourceVersion");
});
