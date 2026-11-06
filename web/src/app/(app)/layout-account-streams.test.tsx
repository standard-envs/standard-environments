import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AccountScopedShell } from "@/components/account-scoped-shell";
import { BenchmarkCacheProvider } from "@/lib/benchmark-cache/provider";
import { IdentityProvider } from "@/lib/identity";
import { useLiveSubjects } from "@/lib/live-events";

const fake = vi.hoisted(/** Hold real provider transport fixtures. */ () => ({ open: vi.fn(), zeroOpen: vi.fn(), zeroClose: vi.fn() }));
vi.mock("@/lib/benchmark-cache/client", /** Keep cache initialization under test control. */ () => ({
  setBenchmarkCache: vi.fn(), clearBenchmarkCache: vi.fn(),
  BenchmarkCache: /** Provide the minimal cache used by the provider. */ class {
    epoch = 1;
    /** Keep the verified cache scope. */
    constructor(readonly scope: string) {}
    /** Wait for the test to release cache initialization. */
    async open() { await fake.open(); return false; }
    /** Close the fake cache. */
    close() {}
  },
}));
vi.mock("@rocicorp/zero", /** Preserve schema helpers and replace only the network replica. */ async (original) => ({
  ...await original<typeof import("@rocicorp/zero")>(),
  Zero: /** Record the real provider's connection and disposal. */ class {
    /** Track a new identity-scoped replica. */
    constructor() { fake.zeroOpen(); }
    /** Record replica disposal. */
    close() { fake.zeroClose(); return Promise.resolve(); }
  },
}));
vi.mock("next/navigation", /** Keep the workspace on one route. */ () => ({ usePathname: /** Read the route. */ () => "/tasks", useSearchParams: /** Read the query. */ () => new URLSearchParams(), useRouter: /** Supply navigation methods. */ () => ({ push: vi.fn() }) }));
vi.mock("next/dynamic", /** Mount a real private live subscription in the reader. */ () => ({ default: /** Create the reader stub. */ () => /** Subscribe while documentation remains mounted. */ function Reader() { useLiveSubjects(["docs_drafts"], ["docs-drafts"]); return <p>Private Drafts and Feedback</p>; } }));
vi.mock("@/data/page-views-client", /** Avoid unrelated page-view requests. */ () => ({ sendPageView: vi.fn() }));

/** Deliver an account-change broadcast to the real cache provider. */
class TestChannel {
  static current: TestChannel | undefined;
  onmessage?: (event: { data: unknown }) => void;
  /** Retain the simulated broadcast channel. */
  constructor() { TestChannel.current = this; }
  /** Ignore outgoing broadcasts. */
  postMessage() {}
  /** Release this simulated channel. */
  close() { TestChannel.current = undefined; }
}

/** Record live streams opened and closed by the real live-events provider. */
class TestEventSource {
  static instances: TestEventSource[] = [];
  static CLOSED = 2;
  readyState = 1;
  onmessage = null;
  onerror = null;
  close = vi.fn();
  /** Record an opened stream. */
  constructor(readonly url: string) { TestEventSource.instances.push(this); }
  /** Accept registered stream callbacks. */
  addEventListener() {}
}

beforeEach(/** Install controlled transport and cache fixtures. */ () => {
  localStorage.clear(); fake.open.mockReset(); fake.zeroOpen.mockReset(); fake.zeroClose.mockReset();
  TestChannel.current = undefined; TestEventSource.instances = [];
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("Worker", /** Enable cache initialization. */ class {});
  vi.stubGlobal("BroadcastChannel", TestChannel); vi.stubGlobal("EventSource", TestEventSource);
  vi.stubGlobal("fetch", vi.fn(/** Return a scoped Zero credential. */ async () => Response.json({ token: "sync-jwt" })));
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
});
afterEach(/** Restore globals and unmount active providers. */ () => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it.each(["ready", "pending"])("closes real Zero and live transports on account change while cache is %s", /** Verify provider teardown in either cache state. */ async (phase) => {
  let finish!: () => void;
  fake.open.mockImplementation(/** Pause cache setup until explicitly released. */ () => new Promise<void>(/** Retain the release callback. */ (resolve) => { finish = resolve; }));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-a", role: "admin", displayName: "Admin", canReview: true }}><BenchmarkCacheProvider shell><AccountScopedShell><p>Private route content</p></AccountScopedShell></BenchmarkCacheProvider></IdentityProvider></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  await screen.findByText("Private Drafts and Feedback");
  await waitFor(/** Wait for the actual providers to open both transports. */ () => { expect(fake.zeroOpen).toHaveBeenCalledTimes(1); expect(TestEventSource.instances).toHaveLength(1); });
  if (phase === "ready") {
    await act(/** Complete cache initialization before changing account. */ async () => finish());
    expect(fake.zeroOpen).toHaveBeenCalledTimes(1); expect(TestEventSource.instances).toHaveLength(1);
  }
  act(/** Report a different account in another tab. */ () => TestChannel.current?.onmessage?.({ data: { identity: true, scope: "other-account" } }));
  expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
  expect(fake.zeroClose).toHaveBeenCalledTimes(1);
  expect(TestEventSource.instances[0]?.close).toHaveBeenCalledTimes(1);
  if (phase === "pending") await act(/** Resolve the abandoned old-account cache setup. */ async () => finish());
  expect(fake.zeroOpen).toHaveBeenCalledTimes(1); expect(TestEventSource.instances).toHaveLength(1);
  expect(screen.queryByText("Private Drafts and Feedback")).not.toBeInTheDocument();
});
