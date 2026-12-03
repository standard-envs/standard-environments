import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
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
vi.mock("@/lib/zero-reads", () => ({ ZeroReadProvider: ({ children }: { children: ReactNode }) => <>{children}</> }));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("shows a cold authenticated page immediately without starting a benchmark worker", async () => {
  const workerStarts = vi.fn();
  const deleteDatabase = vi.fn(() => ({}));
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
  const aborted = vi.fn();
  const pending = client.fetchQuery({ queryKey: ["custom-benchmarks", "alice", "list"], queryFn: ({ signal }) => new Promise<never>(() => signal.addEventListener("abort", aborted)) }).catch(() => undefined);
  const { act } = await import("@testing-library/react");
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <p>Alice&apos;s private page</p> })}</QueryClientProvider>);
  expect(screen.getByText("Alice's private page")).toBeVisible();
  expect(channel?.onmessage).toBeDefined();
  await act(async () => { channel?.onmessage?.({ data: { identity: true, scope: "another-account" } }); });
  expect(screen.queryByText("Alice's private page")).not.toBeInTheDocument();
  expect(client.getQueryData(["datasets", "alice", "detail"])).toBeUndefined();
  expect(aborted).toHaveBeenCalledOnce();
  await pending;
  client.clear();
});


it("never renders prior benchmark data under a new viewer", () => {
  const client = new QueryClient();
  client.setQueryData(["datasets", "alice", "detail"], "private Alice");
  const seen: [string, unknown][] = [];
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

it("purges every displayed benchmark when an authorized read is refused", async () => {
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
  const error = Object.assign(new Error("forbidden"), { status: 403 });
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
  const first = await AppLayout({ children: <p>First</p> });
  const second = await AppLayout({ children: <p>Second</p> });
  render(<><QueryClientProvider client={a}>{first}</QueryClientProvider><QueryClientProvider client={b}>{second}</QueryClientProvider></>);
  const { act } = await import("@testing-library/react");
  await act(async () => { await a.invalidateQueries({ queryKey: key }); });
  expect(b.getQueryState(key)?.isInvalidated).toBe(true);
  expect(b.getQueryState(["datasets", "alice", "other"])?.isInvalidated).toBe(false);
  a.clear(); b.clear();
});


it("deduplicates simultaneous invalidations of one active benchmark read", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const key = ["datasets", "alice", "one"];
  client.setQueryData(key, "old");
  const read = vi.fn(async () => "fresh");
  function Page() {
    const query = useQuery({ queryKey: key, queryFn: read });
    return <p>{query.data}</p>;
  }
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <Page /> })}</QueryClientProvider>);
  const { act } = await import("@testing-library/react");
  await act(async () => { await Promise.all([client.invalidateQueries({ queryKey: key }), client.invalidateQueries({ queryKey: key })]); });
  expect(read).toHaveBeenCalledOnce();
  expect(await screen.findByText("fresh")).toBeVisible();
  client.clear();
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

it("replaces a benchmark read that began before an invalidation", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const key = ["datasets", "alice", "one"];
  client.setQueryData(key, "old");
  const aborted = vi.fn();
  let calls = 0;
  const read = vi.fn(({ signal }: { signal: AbortSignal }) => ++calls === 1
    ? new Promise<string>(() => signal.addEventListener("abort", aborted)) : Promise.resolve("fresh"));
  function Page() { const query = useQuery({ queryKey: key, queryFn: read }); return <p>{query.data}</p>; }
  render(<QueryClientProvider client={client}>{await AppLayout({ children: <Page /> })}</QueryClientProvider>);
  const { act } = await import("@testing-library/react");
  await act(async () => { void client.refetchQueries({ queryKey: key }); });
  expect(read).toHaveBeenCalledOnce();
  await act(async () => { await client.invalidateQueries({ queryKey: key }); });
  expect(aborted).toHaveBeenCalledOnce();
  expect(read).toHaveBeenCalledTimes(2);
  expect(await screen.findByText("fresh")).toBeVisible();
  client.clear();
});
