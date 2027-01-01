import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AccountScopedShell } from "@/components/account-scoped-shell";
import { IdentityProvider } from "@/lib/identity";
import { useLiveSubjects } from "@/lib/live-events";
import { syncJwt } from "@/lib/zero-reads.test-support";

const fake = vi.hoisted(/** Hold real provider transport fixtures. */ () => ({ zeroOpen: vi.fn(), zeroClose: vi.fn() }));
vi.mock("@rocicorp/zero", /** Preserve schema helpers and replace only the network replica. */ async (original) => ({
  ...await original<typeof import("@rocicorp/zero")>(),
  Zero: /** Record the real provider's connection and disposal. */ class {
    /** Track a new identity-scoped replica. */
    constructor() { fake.zeroOpen(); }
    /** The state a new Zero 1.12 client starts in, which the provider watches (STA-890). */
    connection = { state: { current: { name: "initializing" }, subscribe: /** Hold no listener: this replica never changes state. */ () => /** Nothing to release. */ () => undefined } };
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
  localStorage.clear(); fake.zeroOpen.mockReset(); fake.zeroClose.mockReset();
  TestChannel.current = undefined; TestEventSource.instances = [];
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("Worker", /** Enable cache initialization. */ class {});
  vi.stubGlobal("BroadcastChannel", TestChannel); vi.stubGlobal("EventSource", TestEventSource);
  vi.stubGlobal("fetch", vi.fn(/** Return a scoped Zero credential. */ async () => Response.json({ token: syncJwt("sync-jwt", "admin-a") })));
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
  Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
});
afterEach(/** Restore globals and unmount active providers. */ () => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("closes real Zero and live transports on account change", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-a", role: "admin", displayName: "Admin", canReview: true }}><AccountScopedShell><p>Private route content</p></AccountScopedShell></IdentityProvider></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: /Admin/i }));
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  await screen.findByText("Private Drafts and Feedback");
  await waitFor(() => { expect(fake.zeroOpen).toHaveBeenCalledTimes(1); expect(TestEventSource.instances).toHaveLength(1); });
  act(() => TestChannel.current?.onmessage?.({ data: { identity: true, scope: "other-account" } }));
  expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
  expect(fake.zeroClose).toHaveBeenCalledTimes(1);
  expect(TestEventSource.instances[0]?.close).toHaveBeenCalledTimes(1);
  expect(screen.queryByText("Private Drafts and Feedback")).not.toBeInTheDocument();
});
