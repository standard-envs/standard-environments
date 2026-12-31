import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";

import AppLayout from "./layout";
import { AccountScopedShell } from "@/components/account-scoped-shell";
import { IdentityProvider, useIdentity } from "@/lib/identity";

vi.mock("@/lib/auth-config", () => ({ workosEnabled: () => true }));
vi.mock("@/lib/auth-session", () => ({ authenticatedIdentity: async () => ({ userId: "alice", role: "admin", displayName: "Alice", canReview: true }) }));
vi.mock("@/components/read-intent-prefetch", () => ({ ReadIntentPrefetch: () => null }));
vi.mock("@/components/app-shell", () => ({ AppShell: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/components/profile-gate", () => ({ ProfileGate: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/lib/live-events", () => ({ LiveEventsProvider: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/lib/viewer-cache", () => ({ ViewerQueryClient: ({ children }: { children: ReactNode }) => <>{children}</> }));
vi.mock("@/lib/zero-reads", () => ({ ZeroReadProvider: ({ children }: { children: ReactNode }) => <>{children}</>, useZeroListChange: () => undefined }));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("shows a cold authenticated page immediately without starting a benchmark worker", async () => {
  const workerStarts = vi.fn();
  const requests: { onerror?: () => void; onblocked?: () => void }[] = [];
  const deleteDatabase = vi.fn(() => { const request: { onerror?: () => void; onblocked?: () => void } = {}; requests.push(request); return request; });
  vi.stubGlobal("indexedDB", { deleteDatabase });
  vi.stubGlobal("Worker", class {});
  vi.stubGlobal("SharedWorker", class {
    port = { start() {}, close() {}, postMessage() {} };
    constructor() { workerStarts(); }
  });
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  expect(screen.getByText("Benchmark page")).toBeVisible();
  expect(workerStarts).not.toHaveBeenCalled();
  expect(deleteDatabase).toHaveBeenCalledOnce();
  expect(deleteDatabase).toHaveBeenCalledWith("ge-benchmark-cache-v1");
  cleanup();
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Second load</p> })}</QueryClientProvider>);
  expect(screen.getByText("Second load")).toBeVisible();
  expect(deleteDatabase).toHaveBeenCalledOnce();
  requests[0].onerror?.();
  cleanup();
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Third load</p> })}</QueryClientProvider>);
  expect(screen.getByText("Third load")).toBeVisible();
  expect(deleteDatabase, "RETRY_AFTER_DELETE_ERROR").toHaveBeenCalledTimes(2);
  client.clear();
});

it("clears prior benchmark results and cancels reads when another tab changes account", async () => {
  let channel: { onmessage?: (event: { data: unknown }) => void } | undefined;
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    constructor() { channel = { onmessage: (event) => this.onmessage?.(event) }; }
    postMessage() {}
    close() {}
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["datasets", "alice", "detail"], "Alice's private result");
  client.setQueryData(["search-v2", "benchmarks", "alice", "", "finance", {}], { pages: [] });
  const aborted = vi.fn();
  const pending = client.fetchQuery({ queryKey: ["custom-benchmarks", "alice", "list"], queryFn: ({ signal }) => new Promise<never>(() => signal.addEventListener("abort", aborted)) }).catch(() => undefined);
  const searchAborted = vi.fn();
  const pendingSearch = client.fetchQuery({ queryKey: ["search-v2", "tasks", "alice", "", "slack", {}], queryFn: ({ signal }) => new Promise<never>(() => signal.addEventListener("abort", searchAborted)) }).catch(() => undefined);
  const { act } = await import("@testing-library/react");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Alice&apos;s private page</p> })}</QueryClientProvider>);
  expect(screen.getByText("Alice's private page")).toBeVisible();
  expect(channel?.onmessage).toBeDefined();
  await act(async () => { channel?.onmessage?.({ data: { identity: true, scope: "another-account" } }); });
  expect(screen.queryByText("Alice's private page")).not.toBeInTheDocument();
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  expect(client.getQueryData(["search-v2", "benchmarks", "alice", "", "finance", {}])).toBeUndefined();
  expect(aborted).toHaveBeenCalledOnce();
  expect(searchAborted).toHaveBeenCalledOnce();
  await pending;
  await pendingSearch;
  client.clear();
});


it("never renders prior benchmark data under a new viewer", () => {
  const client = new QueryClient();
  client.setQueryData(["datasets", "alice", "detail"], "private Alice");
  const seen: [string, unknown][] = [];
  /** Record the identity and cached value this render sees. */
  function Page() {
    const { identity } = useIdentity();
    const query = useQueryClient();
    seen.push([identity.userId, query.getQueryData(["datasets", "alice", "detail"])]);
    return <p>Benchmark page</p>;
  }
  const identity = (userId: string) => ({ userId, role: "admin" as const, displayName: userId, canReview: true });
  const tree = (userId: string) => <QueryClientProvider client={client}><IdentityProvider initialIdentity={identity(userId)}><AccountScopedShell><Page /></AccountScopedShell></IdentityProvider></QueryClientProvider>;
  const rendered = render(tree("alice"));
  rendered.rerender(tree("bob"));
  expect(seen).toContainEqual(["alice", "private Alice"]);
  expect(seen).not.toContainEqual(["bob", "private Alice"]);
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  client.clear();
});

it("clears benchmark results and announces sign-out without starting a worker", async () => {
  const sent: unknown[] = [];
  vi.stubGlobal("BroadcastChannel", class {
    postMessage(value: unknown) { sent.push(value); }
    close() {}
  });
  const worker = vi.fn();
  vi.stubGlobal("SharedWorker", class { constructor() { worker(); } });
  const client = new QueryClient();
  client.setQueryData(["datasets", "alice", "detail"], "private Alice");
  const { clearBenchmarkSession } = await import("@/lib/benchmark-session");
  clearBenchmarkSession(client);
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  expect(sent).toContainEqual({ scope: "", identity: true, purge: true });
  expect(worker).not.toHaveBeenCalled();
  client.clear();
});

it.each([401, 403])("purges every displayed benchmark when an authorized read is refused (%i)", async (status) => {
  const sent: unknown[] = [];
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    postMessage(value: unknown) { sent.push(value); }
    close() {}
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["datasets", "alice", "detail"], "private Alice");
  client.setQueryData(["custom-benchmarks", "alice", "other"], "another private benchmark");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  const error = Object.assign(new Error("refused"), { status });
  await expect(client.fetchQuery({ queryKey: ["custom-benchmarks", "alice", "bench", "members"], queryFn: () => Promise.reject(error) })).rejects.toBe(error);
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  expect(client.getQueryData(["custom-benchmarks", "alice", "other"])).toBeUndefined();
  expect(sent).toContainEqual(expect.objectContaining({ purge: true }));
  client.clear();
});

it("clears only a missing custom benchmark and keeps unrelated results", async () => {
  vi.stubGlobal("BroadcastChannel", class { onmessage?: (event: { data: unknown }) => void; postMessage() {} close() {} });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["custom-benchmarks", "alice", "missing"], "missing detail");
  client.setQueryData(["custom-benchmarks", "alice", "missing", "members"], ["private member"]);
  client.setQueryData(["custom-benchmarks", "alice", "other"], "other detail");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  const error = Object.assign(new Error("missing"), { status: 404 });
  await expect(client.fetchQuery({ queryKey: ["custom-benchmarks", "alice", "missing", "members"], queryFn: () => Promise.reject(error), staleTime: 0 })).rejects.toBe(error);
  expect(client.getQueryData(["custom-benchmarks", "alice", "missing"])).toBeUndefined();
  expect(client.getQueryData(["custom-benchmarks", "alice", "missing", "members"])).toBeUndefined();
  expect(client.getQueryData(["custom-benchmarks", "alice", "other"])).toBe("other detail");
  client.clear();
});

it("invalidates the matching benchmark read in another tab without clearing unrelated reads", async () => {
  const channels = new Set<{ onmessage?: (event: { data: unknown }) => void }>();
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    constructor() { channels.add(this); }
    postMessage(data: unknown) { for (const other of channels) if (other !== this) other.onmessage?.({ data }); }
    close() { channels.delete(this); }
  });
  const a = new QueryClient(), b = new QueryClient();
  const key = ["datasets", "alice", "first"];
  b.setQueryData(key, "old");
  b.setQueryData(["datasets", "alice", "other"], "unrelated");
  /** Observe the matching read in the second tab. */
  function TabB() { const query = useQuery({ queryKey: key, queryFn: async () => "fresh" }); return <p>{String(query.data)}</p>; }
  const first = await AppLayout({ children: <p>First</p> });
  const second = await AppLayout({ children: <><p>Second</p><TabB /></> });
  render(<><QueryClientProvider client={a}>{first}</QueryClientProvider><QueryClientProvider client={b}>{second}</QueryClientProvider></>);
  const { act } = await import("@testing-library/react");
  await act(async () => { await a.invalidateQueries({ queryKey: key }); });
  await waitFor(() => expect(b.getQueryData(key)).toBe("fresh"));
  expect(b.getQueryState(["datasets", "alice", "other"])?.isInvalidated).toBe(false);
  a.clear(); b.clear();
});



it("keeps the page usable when cross-tab messaging is unavailable", async () => {
  vi.stubGlobal("BroadcastChannel", class { constructor() { throw new Error("unavailable"); } });
  const client = new QueryClient();
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  expect(screen.getByText("Benchmark page")).toBeVisible();
  client.clear();
});

it("withdraws a missing benchmark in another tab without rebroadcasting the refusal", async () => {
  const messages: unknown[] = [];
  const channels = new Set<{ onmessage?: (event: { data: unknown }) => void }>();
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    constructor() { channels.add(this); }
    postMessage(data: unknown) { messages.push(data); for (const other of channels) if (other !== this) other.onmessage?.({ data }); }
    close() { channels.delete(this); }
  });
  const a = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const b = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const missing = ["custom-benchmarks", "alice", "missing"];
  b.setQueryData(missing, "missing detail");
  b.setQueryData(["custom-benchmarks", "alice", "other"], "other detail");
  render(<><QueryClientProvider client={a}>{await AppLayout({ children: <p>First</p> })}</QueryClientProvider><QueryClientProvider client={b}>{await AppLayout({ children: <p>Second</p> })}</QueryClientProvider></>);
  const error = Object.assign(new Error("missing"), { status: 404 });
  await expect(a.fetchQuery({ queryKey: [...missing, "members"], queryFn: () => Promise.reject(error) })).rejects.toBe(error);
  expect(b.getQueryData(missing)).toBeUndefined();
  expect(b.getQueryData(["custom-benchmarks", "alice", "other"])).toBe("other detail");
  expect(messages.filter((item) => typeof item === "object" && item !== null && "purge" in item)).toHaveLength(1);
  a.clear(); b.clear();
});

it("masks a purged benchmark result before cancellation settles", async () => {
  let channel: { onmessage?: (event: { data: unknown }) => void } | undefined;
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    /** Expose this stub's message hook to the test. */
    constructor() { channel = { onmessage: (event) => this.onmessage?.(event) }; }
    /** Accept a broadcast without recording it. */
    postMessage() {}
    /** Leave the shared channel set. */
    close() {}
  });
  const client = new QueryClient();
  client.setQueryData(["datasets", "alice", "detail"], "private");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  const cancelled = Promise.withResolvers<void>();
  vi.spyOn(client, "cancelQueries").mockImplementation(async () => {
    await cancelled.promise;
    client.setQueryData(["datasets", "alice", "detail"], "private");
  });
  const { act } = await import("@testing-library/react");
  await act(async () => { channel?.onmessage?.({ data: { scope: JSON.stringify(["alice", "admin", true]), purge: true } }); });
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  expect(client.cancelQueries, "PURGE_CANCELS_IN_FLIGHT").toHaveBeenCalled();
  await act(async () => { cancelled.resolve(); await Promise.resolve(); });
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  client.clear();
});

it("restarts a member read that was in flight before a broad benchmark invalidation", async () => {
  vi.stubGlobal("BroadcastChannel", undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const first = Promise.withResolvers<string>();
  let calls = 0;
  const read = vi.fn(() => ++calls === 1 ? first.promise : Promise.resolve("fresh"));
  /** Show the member read under the session boundary. */
  function Members() {
    const query = useQuery({ queryKey: ["custom-benchmarks", "alice", "bench", "members"], queryFn: read });
    return <p>{query.data ?? "loading"}</p>;
  }
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <Members /> })}</QueryClientProvider>);
  expect(await screen.findByText("loading")).toBeVisible();
  const { act } = await import("@testing-library/react");
  await act(async () => { void client.invalidateQueries({ queryKey: ["custom-benchmarks", "alice"] }); });
  expect(read, "MEMBER_READ_RESTARTED").toHaveBeenCalledTimes(2);
  expect(await screen.findByText("fresh")).toBeVisible();
  client.clear();
});
it("clears a deleted benchmark when its model-groups read is missing", async () => {
  vi.stubGlobal("BroadcastChannel", undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const groups = ["custom-benchmarks", "alice", "bench", "leaderboard", "model-groups", "custom"];
  client.setQueryData(["custom-benchmarks", "alice", "bench"], "detail");
  client.setQueryData(groups, "groups");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  const error = Object.assign(new Error("missing"), { status: 404 });
  await expect(client.fetchQuery({ queryKey: groups, queryFn: () => Promise.reject(error) })).rejects.toBe(error);
  expect(client.getQueryData(["custom-benchmarks", "alice", "bench"])).toBeUndefined();
  client.clear();
});
it("clears a deleted benchmark when its Standard group-editor read is missing", async () => {
  vi.stubGlobal("BroadcastChannel", undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const groups = ["custom-benchmarks", "alice", "bench", "leaderboard", "groups"];
  client.setQueryData(["custom-benchmarks", "alice", "bench"], "detail");
  client.setQueryData(groups, "groups");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  const error = Object.assign(new Error("missing"), { status: 404 });
  await expect(client.fetchQuery({ queryKey: groups, queryFn: () => Promise.reject(error) })).rejects.toBe(error);
  expect(client.getQueryData(["custom-benchmarks", "alice", "bench"])).toBeUndefined();
  client.clear();
});
it("refreshes a custom leaderboard across tabs without touching its group reads", async () => {
  const channels = new Set<{ onmessage?: (event: { data: unknown }) => void }>();
  vi.stubGlobal("BroadcastChannel", class {
    onmessage?: (event: { data: unknown }) => void;
    constructor() { channels.add(this); }
    postMessage(data: unknown) { for (const other of channels) if (other !== this) other.onmessage?.({ data }); }
    close() { channels.delete(this); }
  });
  const a = new QueryClient(), b = new QueryClient();
  const detail = ["custom-benchmarks", "alice", "bench"];
  const board = [...detail, "leaderboard", "custom"];
  const groups = [...detail, "leaderboard", "groups"];
  b.setQueryData(board, "old");
  b.setQueryData(groups, "groups-old");
  const groupsRead = vi.fn(async () => "groups");
  /** Mount the custom leaderboard and its Standard group read in the second tab. */
  function CustomTabs() {
    const boardQuery = useQuery({ queryKey: board, queryFn: async () => "fresh", staleTime: Infinity });
    useQuery({ queryKey: groups, queryFn: groupsRead, staleTime: Infinity });
    return <p>{String(boardQuery.data)}</p>;
  }
  const first = await AppLayout({ children: <p>First</p> });
  const second = await AppLayout({ children: <p>Second</p> });
  render(<><QueryClientProvider client={a}>{first}</QueryClientProvider><QueryClientProvider client={b}>{second}<CustomTabs /></QueryClientProvider></>);
  const { act } = await import("@testing-library/react");
  await act(async () => { await a.invalidateQueries({ queryKey: detail }); });
  await waitFor(() => expect(b.getQueryData(board)).toBe("fresh"));
  expect(b.getQueryData(groups)).toBe("groups-old");
  expect(groupsRead, "GROUP_READ_UNTOUCHED").not.toHaveBeenCalled();
  a.clear(); b.clear();
});

it("clears a deleted benchmark when its Standard groups summary is missing", async () => {
  vi.stubGlobal("BroadcastChannel", undefined);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const summary = ["custom-benchmarks", "alice", "bench", "leaderboard", "groups-summary"];
  client.setQueryData(["custom-benchmarks", "alice", "bench"], "detail");
  client.setQueryData(["custom-benchmarks", "alice", "other"], "other");
  client.setQueryData(summary, "summary");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Benchmark page</p> })}</QueryClientProvider>);
  const error = Object.assign(new Error("missing"), { status: 404 });
  await expect(client.fetchQuery({ queryKey: summary, queryFn: () => Promise.reject(error) })).rejects.toBe(error);
  expect(client.getQueryData(["custom-benchmarks", "alice", "bench"])).toBeUndefined();
  expect(client.getQueryData(summary)).toBeUndefined();
  expect(client.getQueryData(["custom-benchmarks", "alice", "other"])).toBe("other");
  client.clear();
});
