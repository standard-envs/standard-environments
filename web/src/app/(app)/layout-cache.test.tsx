import { useEffect, type ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AccountScopedShell } from "@/components/account-scoped-shell";
import { IdentityProvider } from "@/lib/identity";
import { BenchmarkCacheProvider } from "@/lib/benchmark-cache/provider";

const fake = vi.hoisted(/** Hold the cache-open promise for the layout test. */ () => ({ open: vi.fn(), zeroMount: vi.fn(), zeroClose: vi.fn(), liveMount: vi.fn(), liveClose: vi.fn() }));
vi.mock("@/lib/benchmark-cache/client", /** Provide a cache that opens only when released. */ () => ({
  setBenchmarkCache: vi.fn(), clearBenchmarkCache: vi.fn(),
  BenchmarkCache: /** Open only when the test releases initialization. */ class {
    epoch = 1;
    /** Keep the requested cache identity for queries. */
    constructor(readonly scope: string) {}
    /** Wait for the test to release cache setup. */
    async open() { await fake.open(); return false; }
    /** Close the fake cache. */
    close() {}
  },
}));
vi.mock("@/lib/zero-reads", /** Observe the actual composition's Zero lifecycle. */ () => ({
  ZeroReadProvider: /** Track Zero provider mount and cleanup. */ ({ children }: { children: ReactNode }) => {
    useEffect(/** Connect until the account-scoped provider unmounts. */ () => { fake.zeroMount(); return /** Disconnect Zero. */ () => fake.zeroClose(); }, []);
    return children;
  },
}));
vi.mock("@/lib/live-events", /** Observe the actual composition's live-stream lifecycle. */ () => ({
  LiveEventsProvider: /** Track live provider mount and cleanup. */ ({ children }: { children: ReactNode }) => {
    useEffect(/** Connect until the account-scoped provider unmounts. */ () => { fake.liveMount(); return /** Disconnect the stream. */ () => fake.liveClose(); }, []);
    return children;
  },
  useLiveSubjects: vi.fn(),
}));
vi.mock("next/navigation", /** Keep the app on a stable route. */ () => ({ usePathname: /** Read the test route. */ () => "/tasks", useSearchParams: /** Read the test query. */ () => new URLSearchParams(), useRouter: /** Supply navigation methods. */ () => ({ push: vi.fn() }) }));
vi.mock("next/dynamic", /** Render identifiable private documentation while open. */ () => ({ default: /** Create the reader stub. */ () => /** Show private controls. */ function Reader() { return <p>Private Drafts and Feedback</p>; } }));
vi.mock("@/data/page-views-client", /** Avoid network requests from the shell. */ () => ({ sendPageView: vi.fn() }));

/** Deliver explicit account-change broadcasts in layout checks. */
class TestChannel {
  static current: TestChannel | undefined;
  onmessage?: (event: { data: unknown }) => void;
  /** Retain the simulated cross-tab channel. */
  constructor() { TestChannel.current = this; }
  /** Ignore outgoing test broadcasts. */
  postMessage() {}
  /** Release the simulated channel. */
  close() { TestChannel.current = undefined; }
}

beforeEach(/** Prepare delayed cache and cross-tab fixtures. */ () => {
  localStorage.clear(); fake.open.mockReset(); fake.zeroMount.mockReset(); fake.zeroClose.mockReset(); fake.liveMount.mockReset(); fake.liveClose.mockReset(); TestChannel.current = undefined;
  vi.stubGlobal("Worker", /** Enable the persistent cache path. */ class {}); vi.stubGlobal("BroadcastChannel", TestChannel);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
});
afterEach(/** Restore globals used by the layout test. */ () => { cleanup(); vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("keeps navigation and docs during cache setup, then hides private content on account change", /** Verify shell availability and cross-tab privacy together. */ async () => {
  let finish!: () => void;
  fake.open.mockImplementation(/** Pause cache initialization. */ () => new Promise<void>(/** Retain the release callback. */ (resolve) => { finish = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-a", role: "admin", displayName: "Admin", canReview: true }}><BenchmarkCacheProvider shell><AccountScopedShell><p>Private route content</p></AccountScopedShell></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  expect(fake.zeroMount).toHaveBeenCalledTimes(1); expect(fake.liveMount).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("link", { name: "Evaluations" })).toBeVisible();
  expect(screen.getByText("Loading benchmarks…")).toBeVisible();
  expect(screen.queryByText("Private route content")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  expect(await screen.findByText("Private Drafts and Feedback")).toBeVisible();
  await act(/** Complete cache initialization. */ async () => finish());
  expect(await screen.findByText("Private route content")).toBeVisible();
  expect(fake.zeroMount).toHaveBeenCalledTimes(1); expect(fake.liveMount).toHaveBeenCalledTimes(1);
  expect(fake.zeroClose).not.toHaveBeenCalled(); expect(fake.liveClose).not.toHaveBeenCalled();
  await waitFor(/** Wait for the account-change listener. */ () => expect(TestChannel.current?.onmessage).toBeDefined());
  act(/** Simulate a different account in another tab. */ () => TestChannel.current?.onmessage?.({ data: { identity: true, scope: "other-account" } }));
  expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
  expect(fake.zeroClose).toHaveBeenCalledTimes(1); expect(fake.liveClose).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("link", { name: "Evaluations" })).toBeVisible();
  expect(screen.queryByText("Private Drafts and Feedback")).not.toBeInTheDocument();
  expect(screen.queryByText("Private route content")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /documentation/i })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Open command palette" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Review" })).not.toBeInTheDocument();
});

it("blocks private documentation if the account changes while cache setup is pending", /** Keep late cache setup from reviving a stale account. */ async () => {
  let finish!: () => void;
  fake.open.mockImplementation(/** Pause cache initialization. */ () => new Promise<void>(/** Retain the release callback. */ (resolve) => { finish = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-a", role: "admin", displayName: "Admin", canReview: true }}><BenchmarkCacheProvider shell><AccountScopedShell><p>Private route content</p></AccountScopedShell></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  expect(await screen.findByText("Private Drafts and Feedback")).toBeVisible();
  expect(TestChannel.current?.onmessage).toBeDefined();
  expect(fake.zeroMount).toHaveBeenCalledTimes(1); expect(fake.liveMount).toHaveBeenCalledTimes(1);
  act(/** Deliver an account change before cache opening finishes. */ () => TestChannel.current?.onmessage?.({ data: { identity: true, scope: "other-account" } }));
  expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
  expect(screen.queryByText("Private Drafts and Feedback")).not.toBeInTheDocument();
  expect(fake.zeroClose).toHaveBeenCalledTimes(1); expect(fake.liveClose).toHaveBeenCalledTimes(1);
  await act(/** Resolve the old account's delayed cache open. */ async () => finish());
  expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
  expect(screen.queryByText("Private route content")).not.toBeInTheDocument();
  expect(fake.zeroMount).toHaveBeenCalledTimes(1); expect(fake.liveMount).toHaveBeenCalledTimes(1);
});
