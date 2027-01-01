import { useEffect, type ReactNode } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { AccountScopedShell } from "@/components/account-scoped-shell";
import { IdentityProvider } from "@/lib/identity";
import { viewerScope } from "@/lib/early-mint";
import { AccountRecoveryShell } from "@/components/app-shell";

const fake = vi.hoisted(/** Hold the fixture spies for the layout test. */ () => ({ zeroMount: vi.fn(), zeroClose: vi.fn(), liveMount: vi.fn(), liveClose: vi.fn(), listMovedTo: undefined as number | undefined }));
vi.mock("@/lib/zero-reads", /** Observe the actual composition's Zero lifecycle. */ () => ({
  ZeroReadProvider: /** Track Zero provider mount and cleanup. */ ({ children }: { children: ReactNode }) => {
    useEffect(/** Connect until the account-scoped provider unmounts. */ () => { fake.zeroMount(); return /** Disconnect Zero. */ () => fake.zeroClose(); }, []);
    return children;
  },
  useZeroListChange: /** The viewer's list generation. */ () => fake.listMovedTo,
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
  localStorage.clear(); fake.zeroMount.mockReset(); fake.zeroClose.mockReset(); fake.liveMount.mockReset(); fake.liveClose.mockReset(); fake.listMovedTo = undefined; TestChannel.current = undefined;
  vi.stubGlobal("Worker", /** Enable the persistent cache path. */ class {}); vi.stubGlobal("BroadcastChannel", TestChannel);
  Object.defineProperty(navigator, "locks", { configurable: true, value: {} });
});
afterEach(/** Restore globals used by the layout test. */ () => { cleanup(); vi.unstubAllGlobals(); Object.defineProperty(navigator, "locks", { configurable: true, value: undefined }); });

it("renders a neutral recovery shell without opening account-scoped reads", () => {
  render(<AccountRecoveryShell notice="Account verification is temporarily unavailable. Reload to try again." />);
  expect(screen.getByRole("status")).toHaveTextContent("Account verification is temporarily unavailable.");
  expect(screen.getByRole("button", { name: "Reload" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Benchmarks" })).toBeVisible();
  expect(screen.queryByRole("button", { name: /switch identity|documentation|command palette/i })).not.toBeInTheDocument();
  expect(fake.zeroMount).not.toHaveBeenCalled();
  expect(fake.liveMount).not.toHaveBeenCalled();
});

it("blocks with the reload notice when the document's mint heard another account before mount", () => {
  // What the early-mint script leaves after another tab announces a different account: a credential-free mark.
  Object.assign(document, { __geEarlyMint: { take: () => "changed", cancel: vi.fn(), adopt: () => undefined, changed: viewerScope({ userId: "admin-a", role: "admin", canReview: true }) } });
  try {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-a", role: "admin", displayName: "Admin", canReview: true }}><AccountScopedShell><p>Private route content</p></AccountScopedShell></IdentityProvider></QueryClientProvider>);
    expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Reload" })).toBeVisible();
    expect(screen.queryByText("Private route content")).not.toBeInTheDocument();
  } finally {
    delete (document as unknown as { __geEarlyMint?: unknown }).__geEarlyMint;
  }
});

it("keeps showing a viewer the document's mark was not heard for", () => {
  // The document was rendered for admin-a and heard another account; the tab now shows admin-b.
  Object.assign(document, { __geEarlyMint: { take: () => "changed", cancel: vi.fn(), adopt: () => undefined, changed: viewerScope({ userId: "admin-a", role: "admin", canReview: true }) } });
  try {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-b", role: "admin", displayName: "Admin", canReview: true }}><AccountScopedShell><p>Private route content</p></AccountScopedShell></IdentityProvider></QueryClientProvider>);
    expect(screen.getByText("Private route content")).toBeVisible();
    expect(screen.queryByText("Your account changed in another tab.")).not.toBeInTheDocument();
  } finally {
    delete (document as unknown as { __geEarlyMint?: unknown }).__geEarlyMint;
  }
});

it("shows navigation and private content immediately, then hides it on account change", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "admin-a", role: "admin", displayName: "Admin", canReview: true }}><AccountScopedShell><p>Private route content</p></AccountScopedShell></IdentityProvider></QueryClientProvider>);
  expect(fake.zeroMount).toHaveBeenCalledTimes(1); expect(fake.liveMount).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("link", { name: "My benchmarks" })).toBeVisible();
  expect(screen.getByText("Private route content")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /Admin/i }));
  fireEvent.click(screen.getByRole("button", { name: "Open documentation" }));
  expect(await screen.findByText("Private Drafts and Feedback")).toBeVisible();
  await waitFor(() => expect(TestChannel.current?.onmessage).toBeDefined());
  act(() => TestChannel.current?.onmessage?.({ data: { identity: true, scope: "other-account" } }));
  expect(screen.getByText("Your account changed in another tab.")).toBeVisible();
  expect(fake.zeroClose).toHaveBeenCalledTimes(1); expect(fake.liveClose).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("link", { name: "My benchmarks" })).toBeVisible();
  expect(screen.queryByRole("link", { name: "Hub" })).not.toBeInTheDocument();
  expect(screen.queryByText("Private Drafts and Feedback")).not.toBeInTheDocument();
  expect(screen.queryByText("Private route content")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /documentation/i })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Open command palette" })).not.toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Review" })).not.toBeInTheDocument();
});

it("forgets a task read before the account's access changed", () => {
  const client = new QueryClient();
  client.setQueryData(["task-preview-workspace", "task", "member"], "a teammate's task");
  /** The app open at any page. */
  const app = () => <QueryClientProvider client={client}><IdentityProvider initialIdentity={{ userId: "member", role: "contributor", displayName: "Member", canReview: false }}><AccountScopedShell><p>Any page</p></AccountScopedShell></IdentityProvider></QueryClientProvider>;
  const view = render(app());
  expect(client.getQueryData(["task-preview-workspace", "task", "member"])).toBe("a teammate's task");
  fake.listMovedTo = 5;
  view.rerender(app());
  expect(client.getQueryData(["task-preview-workspace", "task", "member"])).toBeUndefined();
});
