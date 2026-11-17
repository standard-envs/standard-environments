import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ComponentType } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { markContent, startNavigation, type FallbackReason } from "./page-reads";
import registry from "./page-reads.json";
import { fallbacks, loads } from "@/test/beacons";
import type { DeadlineReason, LeaderboardReason } from "./zero-fallback.test-support";
import { ZeroReadProvider, useInvalidateZeroReadClient, useZeroAnalysisFiles, useZeroJobs, useZeroReadClient, useZeroRunGroupList, useZeroTrialDisplay } from "./zero-reads";

const sync = vi.hoisted(() => ({ constructFails: false, options: [] as Record<string, unknown>[], listeners: [] as ((...args: unknown[]) => void)[], connection: "connected", connectionListeners: new Set<(state: { name: string }) => void>() }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "alice" } }) }));
vi.mock("../../../services/zero/src/schema", () => ({ schema: {} }));
vi.mock("../../../services/zero/src/queries", () => ({ ANALYSIS_FILE_PAGE: 2, queries: { analyses: { files: vi.fn((args) => args) }, trials: { display: vi.fn((args) => args) }, jobs: { viewport: vi.fn((args) => args) }, runGroups: { forSource: vi.fn((args) => args) } } }));
vi.mock("@rocicorp/zero", () => ({
  Zero: class {
    connection = { connect: vi.fn(), state: { get current() { return { name: sync.connection }; },
      /** Report each connection-state change until unsubscribed. */
      subscribe: (listener: (state: { name: string }) => void) => { sync.connectionListeners.add(listener); return () => { sync.connectionListeners.delete(listener); }; } } };
    /** Record the options the provider chose, or fail as a client that cannot be built does. */
    constructor(options: Record<string, unknown>) { if (sync.constructFails) throw new Error("zero cannot start"); sync.options.push(options); }
    /** Register the real hook's listener without a network cache. */
    materialize() { return { addListener: (listener: (...args: unknown[]) => void) => { sync.listeners.push(listener); return vi.fn(); }, destroy: vi.fn() }; }
    /** Release the replica. */
    close() { return Promise.resolve(); }
  },
}));

let cases = 0;
let fetcher: ReturnType<typeof vi.fn>;

/** Answer the token mint; any other request is accepted. */
function stubFetch(token: Response | (() => Response)) {
  fetcher = vi.fn(async (url: string) => (url === "/api/ge/sync/token" ? (typeof token === "function" ? token() : token.clone()) : new Response(null, { status: 204 })));
  vi.stubGlobal("fetch", fetcher);
}


/** Move the fake replica to a connection state and tell every subscriber. */
const connectTo = (name: string) => { sync.connection = name; for (const listener of [...sync.connectionListeners]) listener({ name }); };

/** One Zero list read that falls back to REST, as the run groups of a benchmark do. */
function Probe() {
  const groups = useZeroRunGroupList({ kind: "custom", id: "b1" }, true);
  const invalidate = useInvalidateZeroReadClient();
  const client = useZeroReadClient();
  return <button type="button" onClick={() => client && invalidate(client)}>{groups === undefined ? "rest" : Array.isArray(groups) ? "rows" : typeof groups === "object" ? "marker" : "pending"}</button>;
}

beforeEach(() => {
  // A fresh path is a fresh page view, so an earlier case's reports do not hide this one's.
  cases += 1;
  window.history.pushState({}, "", `/case-${cases}`);
  startNavigation();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  stubFetch(Response.json({ token: "sync-jwt" }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  sync.constructFails = false; sync.options.length = 0; sync.listeners.length = 0; sync.connection = "connected";
});

/** Every reason but the two a stored leaderboard page gives and the deadline's `slow`, each with the state that makes the provider or a read report it. */
const CASES: Record<Exclude<FallbackReason, LeaderboardReason | DeadlineReason>, () => Promise<void>> = {
  "no-url": async () => {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  },
  "mint-failed": async () => {
    stubFetch(new Response(null, { status: 503 }));
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  },
  "connect-failed": async () => {
    sync.constructFails = true;
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  },
  skew: async () => {
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    act(() => (sync.options[0].onUpdateNeeded as () => void)());
  },
  revoked: async () => {
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    act(() => screen.getByRole("button").click());
  },
  "not-answering": async () => {
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => connectTo("offline"));
  },
  withdrawn: async () => {
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([{ groupId: "g1", summary: {} }], "complete"));
    act(() => sync.listeners[0]([], "complete"));
  },
};

it.each(Object.keys(CASES) as (keyof typeof CASES)[])("reports %s the one time a page view's read answers from REST for it", async (reason) => {
  await CASES[reason]();
  await waitFor(() => expect(fallbacks()).toEqual([`runGroups.forSource: ${reason}`]));
  // A re-render, or the read asking again, adds nothing to the page view.
  act(() => { window.dispatchEvent(new Event("focus")); });
  expect(fallbacks()).toHaveLength(1);
});

it("has a case for every reason in the registry that this file or the leaderboard test drives", () => {
  const elsewhere: (LeaderboardReason | DeadlineReason)[] = ["no-row", "uncut", "slow"];
  expect([...Object.keys(CASES), ...elsewhere].sort()).toEqual(Object.keys(registry.reasons).sort());
});

it("reports a list read's complete empty answer as no-row", async () => {
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  await waitFor(() => expect(fallbacks()).toEqual(["runGroups.forSource: no-row"]));
});

it("reports a complete empty file list as no-row, since REST answers in its place", async () => {
  /** One analysis's file list, which the replica may hold none of. */
  function Files() {
    const files = useZeroAnalysisFiles("a1", true);
    return <span>{Array.isArray(files) ? files.length : "waiting"}</span>;
  }
  render(<ZeroReadProvider><Files /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  await waitFor(() => expect(fallbacks()).toEqual(["analyses.files: no-row"]));
});

it("reports a trial display read that the build cannot sync, and one Zero answers with no row", async () => {
  /** One trial artifact's display row, which REST answers when Zero cannot. */
  function Display() {
    return <span>{String(useZeroTrialDisplay("t1", "a.md", true))}</span>;
  }
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  render(<ZeroReadProvider><Display /></ZeroReadProvider>);
  await waitFor(() => expect(fallbacks()).toEqual(["trials.display: no-url"]));
  cleanup();

  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  window.history.pushState({}, "", "/case-display");
  startNavigation();
  render(<ZeroReadProvider><Display /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](undefined, "complete"));
  await waitFor(() => expect(fallbacks()).toEqual(["trials.display: no-url", "trials.display: no-row"]));
});

it("reports nothing while a replica is on its way, or for a read that REST only ever overlays", async () => {
  /** An overlay: REST answers beside it whether or not Zero does. */
  function Overlay() {
    return <span>{String(useZeroJobs(["j1"], true) === undefined)}</span>;
  }
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  render(<ZeroReadProvider><Overlay /></ZeroReadProvider>);
  expect(screen.getByText("true")).toBeTruthy();
  await act(async () => { await Promise.resolve(); });
  expect(fallbacks()).toEqual([]);
});

/** A benchmark's run groups, read as a list. */
function ListRead() {
  return <span>{String(useZeroRunGroupList({ kind: "custom", id: "b1" }, true) === undefined)}</span>;
}

/** One trial artifact's display row, read as a single row. */
function DisplayRead() {
  return <span>{String(useZeroTrialDisplay("t1", "a.md", true))}</span>;
}

/** One analysis's file walk, read page by page. */
function FilesRead() {
  return <span>{String(useZeroAnalysisFiles("a1", true))}</span>;
}

/** Each kind of Zero read that times a page's first rows, with the rows its replica delivers. */
const FIRST_ROWS: Record<string, [ComponentType, unknown]> = {
  list: [ListRead, [{ groupId: "g1", summary: {} }]],
  row: [DisplayRead, { trialId: "t1", name: "a.md" }],
  walk: [FilesRead, [{ path: "a.md" }]],
};

it.each(Object.keys(FIRST_ROWS))("times a page from the first rows a %s read gets, and the token and connection before them", async (kind) => {
  const [Read, rows] = FIRST_ROWS[kind];
  render(<ZeroReadProvider><Read /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](rows, "complete"));
  markContent();
  expect(loads()[0]).toMatchObject({ tokenMs: expect.any(Number), connectedMs: expect.any(Number), firstRowsMs: expect.any(Number) });
});
