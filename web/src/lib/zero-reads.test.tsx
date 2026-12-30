import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, render, renderHook, screen, waitFor } from "@testing-library/react";
import { type ReactNode, useCallback, useEffect, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

import { useBehindForksSummary } from "@/data/behind-forks-hooks";
import { zeroCustomBenchmark } from "@/data/custom-benchmarks.test-support";
import { SYNC_TOKEN_PATH } from "./early-mint";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { UUID_PATTERN, isZeroRevoked, zeroPackage, ZeroReadProvider, useInvalidateZeroReadClient, useZeroActiveRuns, useZeroDisplay, useZeroRows, useZeroRunList, useZeroRunsByIds, useZeroBoardParts, publicSelection, grantSelection, useZeroPublicAnalyze, useZeroAnalyzeGrant, useZeroCampaign, useZeroCustomBenchmark, useZeroCampaignCards, useZeroCampaignTasks, useZeroCanonicalMemberPage, useZeroReadClient, useZeroTaskDisplay, useZeroTrialDisplay, useZeroVaultCredentials, useZeroVaultEndpoints, useZeroPluginCards, useZeroPluginPicks, useZeroPluginSettings, useZeroPluginRoleSettings, useZeroPluginSources, type DisplayView, type ZeroRowsOptions } from "./zero-reads";
import { connectTo, heldZeroImport, openRows, pickRow, resetSync, runRow, sync, syncJwt } from "./zero-reads.test-support";
import { useZeroNoClientReason } from "./zero-connection";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", /** Name the Vault query alongside the shared mocked query builders. */ async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { queries: { ...queriesModule.queries, customBenchmarks: {
    ...queriesModule.queries.customBenchmarks,
    get: vi.fn(/** Identify the benchmark header query. */ (args) => ({ benchmark: args })),
  }, vault: {
    credentials: vi.fn(/** Identify the owner credential query. */ (args) => ({ vaultCredentials: args })),
    endpoints: vi.fn(/** Identify the owner endpoint query. */ (args) => ({ vaultEndpoints: args })),
  }, plugins: {
    cards: /** The plugin card query. */ vi.fn((args) => args), picks: /** The own picks query. */ vi.fn((args) => args),
    settings: /** The shared picks query. */ vi.fn((args) => args), roleSettings: /** The role picks query. */ vi.fn((args) => args),
    sources: /** Identify the scoped source query. */ vi.fn((args) => ({ pluginSources: args })),
  } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

afterEach(resetSync);

/** Show why the provider has no client, or that one is mounted. */
function ClientProbe() {
  const client = useZeroReadClient();
  const reason = useZeroNoClientReason();
  return <span data-testid="client">{client ? "mounted" : reason ?? "starting"}</span>;
}

/** One package import that stays pending until the test lets it go. */
function holdImport() {
  let release: (() => void) | undefined;
  let reject: ((reason: unknown) => void) | undefined;
  const gate = new Promise<void>((resolve, fail) => { release = resolve; reject = fail; });
  gate.catch(() => undefined);
  heldZeroImport.gates.push(gate);
  return { release: () => release!(), reject: (reason: unknown) => reject!(reason) };
}

const realLoad = zeroPackage.load;
/** Serve each queued gate as the next package import, then the real one. */
function gatedLoad() {
  heldZeroImport.asked += 1;
  const gate = heldZeroImport.gates.shift();
  return (gate ?? Promise.resolve()).then(() => realLoad());
}
zeroPackage.load = gatedLoad;
afterEach(() => { zeroPackage.load = gatedLoad; });

/** A mint and an import that each stay pending until the test lets them go. */
function holdStart() {
  const imported = holdImport();
  let releaseMint: (() => void) | undefined;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { releaseMint = () => resolve(Response.json({ token: syncJwt("narrow-sync-jwt") })); })));
  return { releaseMint: () => releaseMint!(), releaseImport: imported.release, rejectImport: imported.reject };
}

it("starts the package import while the first mint is still pending, and builds no client yet", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  holdStart();
  render(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(heldZeroImport.asked).toBeGreaterThan(0));
  expect(sync.options).toHaveLength(0);
  expect(screen.getByTestId("client")).toHaveTextContent("starting");
});

it("builds one client with the minted token once the mint and the import both resolve", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const start = holdStart();
  render(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(heldZeroImport.asked).toBeGreaterThan(0));
  await act(async () => { start.releaseMint(); start.releaseImport(); });
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(sync.options[0]).toMatchObject({ userID: "alice", auth: syncJwt("narrow-sync-jwt"), kvStore: "mem" });
  expect(screen.getByTestId("client")).toHaveTextContent("mounted");
});

it("reads REST as connect-failed when the package import rejects, and builds no client", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const start = holdStart();
  render(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(heldZeroImport.asked).toBeGreaterThan(0));
  await act(async () => { start.releaseMint(); start.rejectImport(new Error("chunk")); });
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("connect-failed"));
  expect(sync.options).toHaveLength(0);
});

it("reads REST as mint-failed when the mint fails, even though the import already started", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  holdImport();
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("sync down"); }));
  render(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(heldZeroImport.asked).toBeGreaterThan(0));
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mint-failed"));
  expect(sync.options).toHaveLength(0);
});

it("keeps mint-failed when the import rejects after the mint already failed", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const start = holdStart();
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("sync down"); }));
  render(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(screen.getByTestId("client")).toHaveTextContent("mint-failed"));
  await act(async () => { start.rejectImport(new Error("chunk")); });
  expect(screen.getByTestId("client")).toHaveTextContent("mint-failed");
  expect(sync.options).toHaveLength(0);
});

it("builds one client for the new viewer when both are still pending at the switch", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const start = holdStart();
  const next = holdImport();
  const view = render(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(heldZeroImport.asked).toBe(1));
  sync.userId = "bob";
  view.rerender(<ZeroReadProvider><ClientProbe /></ZeroReadProvider>);
  await waitFor(() => expect(heldZeroImport.asked).toBe(2));
  await act(async () => { start.releaseMint(); next.release(); });
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(sync.options[0]).toMatchObject({ userID: "bob" });
  expect(sync.close).not.toHaveBeenCalled();
});

it("leaves sync disabled without the explicit URL flag", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<ZeroReadProvider>REST content</ZeroReadProvider>);
  expect(fetch).not.toHaveBeenCalled();
  expect(sync.options).toHaveLength(0);
});

it("uses only a dedicated sync credential and closes the old identity's replica", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetch = vi.fn(async () => Response.json({ token: syncJwt("narrow-sync-jwt"), expires_at: 9999999999 }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<ZeroReadProvider>REST content</ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  // The early script's path, so the two mints cannot drift apart.
  expect(fetch).toHaveBeenCalledWith(SYNC_TOKEN_PATH, expect.objectContaining({ method: "POST", cache: "no-store" }));
  // A hidden tab keeps its replica: the largest delay setTimeout accepts, since a larger one fires at once.
  expect(sync.options[0]).toMatchObject({ userID: "alice", context: { userId: "alice", email: "alice@example.test" }, auth: syncJwt("narrow-sync-jwt"), kvStore: "mem", hiddenTabDisconnectDelay: 2 ** 31 - 1 });
  sync.userId = "bob";
  view.rerender(<ZeroReadProvider>REST content</ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(2));
  expect(sync.close).toHaveBeenCalledTimes(1);
  expect(sync.options[1]).toMatchObject({ userID: "bob", context: { userId: "bob", email: "bob@example.test" } });
  view.unmount();
  expect(sync.close).toHaveBeenCalledTimes(2);
});

it.each(["task", "trial"])("retains a %s revocation marker when the sync connection closes", async (kind) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })).mockResolvedValue(new Response(null, { status: 503 })));
    /** Observe content-free removal markers through the provider's credential refresh. */
    function Probe() {
      const task = useZeroTaskDisplay("task", true);
      const trial = useZeroTrialDisplay("trial", "agent/trajectory.json", true);
      return <><span data-testid="task">{JSON.stringify(task)}</span><span data-testid="trial">{JSON.stringify(trial)}</span></>;
    }
    const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    act(() => { for (const listener of sync.listeners) listener({ sourceRevision: "r1" }, "complete"); });
    act(() => { for (const listener of sync.listeners) listener(undefined, "complete"); });
    expect(screen.getByTestId(kind)).toHaveTextContent("zeroReadRevokedAt");
    await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
    expect(sync.close).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId(kind)).toHaveTextContent("zeroReadRevokedAt");
    view.unmount();
  } finally {
    vi.useRealTimers();
  }
});

it("asks for the viewer once per read", () => {
  const asked: number[] = [];
  /** Count the identity reads each read hook makes in one render; the leaderboard page's hook has a key of its own and is not counted. */
  function Probe() {
    let seen = sync.identityReads;
    /** Record the reads made since the last call. */
    const record = () => { asked.push(sync.identityReads - seen); seen = sync.identityReads; };
    useZeroTaskDisplay("task", true); record();
    useZeroTrialDisplay("trial", "agent/trajectory.json", true); record();
    useZeroRows("rows", openRows, pickRow, true); record();
    return null;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  expect(asked).not.toHaveLength(0);
  expect(new Set(asked)).toEqual(new Set([1]));
});

it.each(["task", "trial"])("preserves %s subscription cleanup and resource isolation", async (kind) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Observe one display lane while its subscription identity changes. */
  function Probe({ resourceId, artifactPath, enabled }: { resourceId: string; artifactPath: string; enabled: boolean }) {
    const task = useZeroTaskDisplay(resourceId, enabled && kind === "task");
    const trial = useZeroTrialDisplay(resourceId, artifactPath, enabled && kind === "trial");
    return <span data-testid="display">{JSON.stringify(kind === "task" ? task : trial) ?? "absent"}</span>;
  }
  /** Keep the provider mounted through resource, enablement, and identity transitions. */
  function Contents({ resourceId = "one", artifactPath = "agent/trajectory.json", enabled = true }: { resourceId?: string; artifactPath?: string; enabled?: boolean }) {
    return <ZeroReadProvider><Probe resourceId={resourceId} artifactPath={artifactPath} enabled={enabled} /></ZeroReadProvider>;
  }
  // A switch waits for the replica: an overlay (task) shows nothing, the trial lane reports pending.
  const waiting = kind === "trial" ? "pending" : "absent";
  const view = render(<Contents />);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => { sync.listeners[0](undefined, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("absent");
  act(() => { sync.listeners[0]({ sourceRevision: "private-one" }, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("private-one");
  view.rerender(<Contents resourceId="two" />);
  expect(screen.getByTestId("display")).toHaveTextContent(waiting);
  expect(screen.getByTestId("display")).not.toHaveTextContent("private-one");
  expect(sync.unsubscribe).toHaveBeenCalledTimes(1);
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  act(() => { sync.listeners[1]({ sourceRevision: "private-two" }, "complete"); sync.listeners[1](undefined, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("zeroReadRevokedAt");
  act(() => { sync.listeners[1]({ sourceRevision: "reauthorized-two" }, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("reauthorized-two");
  expect(screen.getByTestId("display")).not.toHaveTextContent("zeroReadRevokedAt");
  view.rerender(<Contents resourceId="two" enabled={false} />);
  expect(screen.getByTestId("display")).toHaveTextContent("absent");
  expect(sync.destroy).toHaveBeenCalledTimes(2);
  view.rerender(<Contents resourceId="two" />);
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  act(() => { sync.listeners[2]({ sourceRevision: "private-alice" }, "complete"); sync.listeners[2](undefined, "complete"); });
  sync.userId = "bob";
  view.rerender(<Contents resourceId="two" />);
  expect(screen.getByTestId("display")).toHaveTextContent(waiting);
  expect(screen.getByTestId("display")).not.toHaveTextContent("private-alice");
  await waitFor(() => expect(sync.listeners).toHaveLength(4));
  act(() => { sync.listeners[3](undefined, "complete"); });
  expect(screen.getByTestId("display")).toHaveTextContent("absent");
  if (kind === "trial") {
    act(() => { sync.listeners[3]({ sourceRevision: "old-artifact" }, "complete"); });
    view.rerender(<Contents resourceId="two" artifactPath="other/trajectory.json" />);
    expect(screen.getByTestId("display")).toHaveTextContent(waiting);
    expect(screen.getByTestId("display")).not.toHaveTextContent("old-artifact");
  }
  view.unmount();
  expect(sync.destroy).toHaveBeenCalledTimes(sync.listeners.length);
  expect(sync.unsubscribe).toHaveBeenCalledTimes(sync.listeners.length);
});

it("keeps a display row through a re-sync's partial answer, and takes a complete empty one as revocation", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show the trial display row the replica serves, or what the hook returns instead. */
  function Probe() { return <span data-testid="trial">{JSON.stringify(useZeroTrialDisplay("trial", "agent/trajectory.json", true))}</span>; }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]({ sourceRevision: "r1" }, "complete"));
  expect(screen.getByTestId("trial")).toHaveTextContent("r1");
  act(() => sync.listeners[0](undefined, "unknown"));
  expect(screen.getByTestId("trial")).toHaveTextContent("r1");
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("trial")).toHaveTextContent("zeroReadRevokedAt");
});

it("reads REST for a disconnect-aware display read once the replica disconnects, and until the reconnect's re-sync completes", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show the display row the replica serves, or "rest" when REST is to answer. */
  function Probe() {
    const materialize = useCallback(
      /** Materialize a synthetic display query with disconnect fallback. */
      (zero: Parameters<Parameters<typeof useZeroDisplay>[1]>[0]) =>
        zero.materialize({ fallbackProbe: { id: "acme" } } as never) as unknown as DisplayView,
      [],
    );
    const detail = useZeroDisplay("acme", materialize, true, "fallback.probe", true);
    return <span data-testid="detail">{detail === undefined ? "rest" : detail === ZERO_PENDING ? "pending" : JSON.stringify(detail)}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]({ id: "acme", name: "Acme" }, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("Acme");
  act(() => connectTo("disconnected", "offline"));
  expect(screen.getByTestId("detail")).toHaveTextContent("rest");
  act(() => connectTo("connected"));
  expect(screen.getByTestId("detail")).toHaveTextContent("rest");
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[1]({ id: "acme", name: "Acme old" }, "unknown"));
  expect(screen.getByTestId("detail")).toHaveTextContent("rest");
  act(() => sync.listeners[1]({ id: "acme", name: "Acme new" }, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("Acme new");
});

it("returns a board's parts once they arrive complete, and a revocation when they go", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one board. */
  function Probe({ id }: { id: string }) {
    const parts = useZeroBoardParts(id, true);
    return <span data-testid="parts">{parts === ZERO_PENDING ? "pending" : parts === undefined ? "rest" : Array.isArray(parts) ? parts.map((p) => p.part).join(",") : "revoked"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="b1" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ boardId: "b1" });
  // The parts arrive under the board's key row the viewer holds; no key row is no parts.
  const held = { boardId: "b1", key: "user:u1", parts: [{ boardId: "b1", part: '["board"]', digest: "d", content: {} }] };
  act(() => sync.listeners[0](held, "unknown"));
  expect(screen.getByTestId("parts")).toHaveTextContent("pending");
  act(() => sync.listeners[0](held, "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent('["board"]');
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent("revoked");
  view.rerender(<ZeroReadProvider><Probe id="b2" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  // Measured cold start: an empty "complete" comes before the grant replicates; still pending.
  act(() => sync.listeners[1](undefined, "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent("pending");
});

it("names a public selection by lower-cased ids, its empty partition as the default, and nothing for an id that is no UUID", () => {
  const benchmark = "C01BEB85-F6C3-41D8-969C-CD36A344EF8E", group = "AAAAAAAA-0000-4000-8000-000000000000";
  expect(publicSelection({ kind: "custom", id: benchmark, groupId: group, partitionId: "" }))
    .toEqual({ benchmarkId: benchmark.toLowerCase(), groupId: group.toLowerCase(), partitionId: null });
  expect(publicSelection({ kind: "custom", id: benchmark, groupId: group, partitionId: "p-1" })).toMatchObject({ partitionId: "p-1" });
  expect(publicSelection({ kind: "custom", id: benchmark, settingsId: group })).toEqual({ benchmarkId: benchmark.toLowerCase(), settingsId: group.toLowerCase() });
  expect(publicSelection({ kind: "custom", id: benchmark, settingsId: "" })).toBeUndefined();
  expect(publicSelection({ kind: "custom", id: "not-a-uuid", groupId: group, partitionId: null })).toBeUndefined();
});

it("returns a public selection's grant with its parts and its outcome, and a withdrawal when the grant goes", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const benchmark = "c01beb85-f6c3-41d8-969c-cd36a344ef8e", group = "aaaaaaaa-0000-4000-8000-000000000000";
  /** Name one shared read's answer. */
  const said = (answer: unknown) => (answer === ZERO_PENDING ? "pending" : answer === undefined ? "rest"
    : typeof answer === "object" && answer && "zeroReadRevokedAt" in answer ? "revoked" : JSON.stringify(answer));
  /** Show what the hook returns for the selection. */
  function Probe() {
    const { grant, state } = useZeroPublicAnalyze({ kind: "custom", id: benchmark, groupId: group, partitionId: "" }, true);
    return <><span data-testid="grant">{said(grant)}</span><span data-testid="state">{said(state)}</span></>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries).toEqual([{ publicView: { benchmarkId: benchmark, groupId: group, partitionId: null } }, { benchmarkId: benchmark, groupId: group, partitionId: null }]);
  const part = { boardId: "b1", part: '["board"]', digest: "d", content: { cells: [], first_view: {} } };
  const judgePart = { boardId: "j1", part: '["board"]', digest: "jd", content: { pairs: [] } };
  act(() => sync.listeners[0]({ boardId: "b1", key: "audience:signed_in", status: { board_id: "b1", judge_board_id: "j1" }, parts: [part], judgeParts: [judgePart] }, "complete"));
  expect(screen.getByTestId("grant")).toHaveTextContent(JSON.stringify({ status: { board_id: "b1", judge_board_id: "j1" },
    parts: [{ part: '["board"]', digest: "d", content: { cells: [], first_view: {} } }], judgeParts: [{ part: '["board"]', digest: "jd", content: { pairs: [] } }], channel: "public" }));
  act(() => sync.listeners[1]({ boardId: "b1", key: "audience:signed_in", waiting: true }, "complete"));
  expect(screen.getByTestId("state")).toHaveTextContent('{"waiting":true}');
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("grant")).toHaveTextContent("revoked");
});

it("names an authorized grant selection by ownerKind and lower-cased ids", () => {
  const benchmark = "C01BEB85-F6C3-41D8-969C-CD36A344EF8E", group = "AAAAAAAA-0000-4000-8000-000000000000";
  expect(grantSelection({ kind: "custom", id: benchmark, groupId: group, partitionId: "" }))
    .toEqual({ ownerKind: "benchmark", ownerId: benchmark.toLowerCase(), groupId: group.toLowerCase(), partitionId: null });
  expect(grantSelection({ kind: "dataset", id: benchmark, settingsId: group }))
    .toEqual({ ownerKind: "dataset", ownerId: benchmark.toLowerCase(), settingsId: group.toLowerCase() });
  expect(grantSelection({ kind: "custom", id: "not-a-uuid", groupId: group, partitionId: null })).toBeUndefined();
});

it("reads authorized grants directly for private benchmarks and falls through on proof-failed public benchmarks across rebuilds", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const benchmark = "c01beb85-f6c3-41d8-969c-cd36a344ef8e", group = "aaaaaaaa-0000-4000-8000-000000000000";
  /** Format one grant or state answer for assertion. */
  const said = (answer: unknown) => (answer === ZERO_PENDING ? "pending" : answer === undefined ? "rest"
    : typeof answer === "object" && answer && "zeroReadRevokedAt" in answer ? "revoked" : JSON.stringify(answer));
  /** Probe `useZeroAnalyzeGrant` for one source. */
  function Probe({ shared }: { shared?: boolean }) {
    const { grant, state, withdrawn } = useZeroAnalyzeGrant({ kind: "custom", id: benchmark, groupId: group, partitionId: "", shared }, true);
    return <><span data-testid="grant">{said(grant)}</span><span data-testid="state">{said(state)}</span><span data-testid="withdrawn">{String(Boolean(withdrawn))}</span></>;
  }
  const part = { boardId: "b1", part: '["board"]', digest: "d", content: { cells: [], first_view: {} } };

  // Private benchmark opens only `grantView` + `grantState` (never `publicView`).
  const priv = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries).toEqual([
    { grantView: { ownerKind: "benchmark", ownerId: benchmark, groupId: group, partitionId: null } },
    { grantState: { ownerKind: "benchmark", ownerId: benchmark, groupId: group, partitionId: null } },
  ]);
  act(() => sync.listeners[0]({ boardId: "b1", key: "user:alice", priority: 1, status: { board_id: "b1", judge_board_id: null }, parts: [part], judgeParts: [] }, "complete"));
  expect(screen.getByTestId("grant")).toHaveTextContent('"channel":"authorized"');
  priv.unmount();
  resetSync();

  // Proof-failed live public benchmark: starts on `public*`, opens `grant*` once public proof fails, and stays mounted when rebuild deletes `public_analyze_states`.
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  render(<ZeroReadProvider><Probe shared /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries).toEqual([
    { publicView: { benchmarkId: benchmark, groupId: group, partitionId: null } },
    { benchmarkId: benchmark, groupId: group, partitionId: null },
  ]);
  act(() => { sync.listeners[0](undefined, "complete"); sync.listeners[1]({ boardId: "b1", key: "audience:signed_in", waiting: false }, "complete"); });
  await waitFor(() => expect(sync.listeners).toHaveLength(4));
  act(() => sync.listeners[2]({ boardId: "b1", key: "user:alice", priority: 1, status: { board_id: "b1", judge_board_id: null }, parts: [part], judgeParts: [] }, "complete"));
  expect(screen.getByTestId("grant")).toHaveTextContent('"channel":"authorized"');
  // Rebuild deletes `public_analyze_states(waiting=false)` AND swaps `analyze_board_grants` -> `analyze_board_states(waiting=true)`.
  act(() => { sync.listeners[1](undefined, "complete"); sync.listeners[2](undefined, "complete"); sync.listeners[3]({ boardId: "b1", key: "user:alice", priority: 1, waiting: true }, "complete"); });
  expect(screen.getByTestId("state")).toHaveTextContent('{"waiting":true}');
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("true");
});

it("clears an obsolete public withdrawal once an authorized replacement grant arrives, while keeping withdrawn true while pending or unreplaced", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const benchmark = "c01beb85-f6c3-41d8-969c-cd36a344ef8e", group = "aaaaaaaa-0000-4000-8000-000000000000";
  /** Format one grant or state answer for assertion. */
  const said = (answer: unknown) => (answer === ZERO_PENDING ? "pending" : answer === undefined ? "rest"
    : typeof answer === "object" && answer && "zeroReadRevokedAt" in answer ? "revoked" : JSON.stringify(answer));
  /** Probe `useZeroAnalyzeGrant` for a live public source transitioning to authorized. */
  function Probe() {
    const { grant, state, withdrawn } = useZeroAnalyzeGrant({ kind: "custom", id: benchmark, groupId: group, partitionId: "", shared: true }, true);
    return <><span data-testid="grant">{said(grant)}</span><span data-testid="state">{said(state)}</span><span data-testid="withdrawn">{String(Boolean(withdrawn))}</span></>;
  }
  const part = { boardId: "b1", part: '["board"]', digest: "d", content: { cells: [], first_view: {} } };
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  // 1. Live public grant is active.
  act(() => {
    sync.listeners[0]({ boardId: "b1", status: { board_id: "b1", judge_board_id: null }, parts: [part], judgeParts: [] }, "complete");
    sync.listeners[1](undefined, "complete");
  });
  expect(screen.getByTestId("grant")).toHaveTextContent('"channel":"public"');
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("false");
  // 2. Public grant is withdrawn after failing public proof; while authorized channel is still pending, withdrawn stays true.
  act(() => {
    sync.listeners[0](undefined, "complete");
    sync.listeners[1]({ boardId: "b1", waiting: false }, "complete");
  });
  await waitFor(() => expect(sync.listeners).toHaveLength(4));
  expect(screen.getByTestId("grant")).toHaveTextContent("pending");
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("true");
  // 3. Replacement authorized grant arrives -> clears obsolete public withdrawal.
  act(() => {
    sync.listeners[2]({ boardId: "b1", key: "user:alice", priority: 1, status: { board_id: "b1", judge_board_id: null }, parts: [part], judgeParts: [] }, "complete");
    sync.listeners[3](undefined, "complete");
  });
  expect(screen.getByTestId("grant")).toHaveTextContent('"channel":"authorized"');
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("false");
  // 4. Subsequent withdrawal of the authorized grant restores withdrawn=true.
  act(() => { sync.listeners[2](undefined, "complete"); });
  expect(screen.getByTestId("grant")).toHaveTextContent("revoked");
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("true");
});

it("reads authorized grants directly with ownerKind='dataset' for dataset boards, without opening public queries", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const dataset = "c01beb85-f6c3-41d8-969c-cd36a344ef8e", group = "aaaaaaaa-0000-4000-8000-000000000000";
  /** Format one grant or state answer for assertion. */
  const said = (answer: unknown) => (answer === ZERO_PENDING ? "pending" : answer === undefined ? "rest"
    : typeof answer === "object" && answer && "zeroReadRevokedAt" in answer ? "revoked" : JSON.stringify(answer));
  /** Probe `useZeroAnalyzeGrant` for a dataset group source. */
  function Probe() {
    const { grant, state, withdrawn } = useZeroAnalyzeGrant({ kind: "dataset", id: dataset, groupId: group, partitionId: "" }, true);
    return <><span data-testid="grant">{said(grant)}</span><span data-testid="state">{said(state)}</span><span data-testid="withdrawn">{String(Boolean(withdrawn))}</span></>;
  }
  const part = { boardId: "b1", part: '["board"]', digest: "d", content: { cells: [], first_view: {} } };
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries).toEqual([
    { grantView: { ownerKind: "dataset", ownerId: dataset, groupId: group, partitionId: null } },
    { grantState: { ownerKind: "dataset", ownerId: dataset, groupId: group, partitionId: null } },
  ]);
  act(() => {
    sync.listeners[0]({ boardId: "b1", key: "audience:signed_in", priority: 5, status: { board_id: "b1", judge_board_id: null }, parts: [part], judgeParts: [] }, "complete");
    sync.listeners[1](undefined, "complete");
  });
  expect(screen.getByTestId("grant")).toHaveTextContent('"channel":"authorized"');
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("false");
  // Rebuild swaps grant for waiting=true state, then withdrawal drops both.
  act(() => {
    sync.listeners[0](undefined, "complete");
    sync.listeners[1]({ boardId: "b1", key: "audience:signed_in", priority: 5, waiting: true }, "complete");
  });
  expect(screen.getByTestId("state")).toHaveTextContent('{"waiting":true}');
  expect(screen.getByTestId("withdrawn")).toHaveTextContent("true");
});

it("returns a campaign's tiles once they arrive complete, and a revocation when they go", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one campaign. */
  function Probe() {
    const tiles = useZeroCampaignTasks("c1", true);
    return <span data-testid="tiles">{tiles === ZERO_PENDING ? "pending" : tiles === undefined ? "rest" : Array.isArray(tiles) ? tiles.map((tile) => `${tile.ordinal}:${tile.state}`).join(",") : "revoked"}</span>;
  }
  /** A tile with only the fields this probe reads. */
  const tile = (ordinal: number, state: string) => ({ campaignId: "c1", taskId: `t${ordinal}`, ordinal, state });
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ campaignId: "c1" });
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([tile(0, "open")], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  // An empty read that has not finished proves nothing was removed.
  act(() => sync.listeners[0]([], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([tile(0, "open"), tile(1, "running")], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("0:open,1:running");
  act(() => sync.listeners[0]([tile(0, "finished"), tile(1, "running")], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("0:finished,1:running");
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("revoked");
});

/** Wait for `sync.listeners` to reach *count* via a one-shot push hook with no timer polling. */
async function awaitListenerCount(count: number): Promise<void> {
  if (sync.listeners.length >= count) return;
  const origPush = sync.listeners.push;
  const ready = new Promise<void>((resolve) => {
    /** Resolve once `sync.listeners` reaches *count* and restore the original `push`. */
    sync.listeners.push = function pushAndNotify(...items) {
      const len = origPush.apply(this, items);
      if (len >= count) {
        sync.listeners.push = origPush;
        resolve();
      }
      return len;
    };
  });
  try {
    await ready;
    await act(async () => {});
  } finally {
    sync.listeners.push = origPush;
  }
}

/** Record actual HTTP starts, including any later canceled by the query client. */
function benchmarkSummaryReader(response?: Promise<Response>) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const starts: string[] = [];
  vi.stubGlobal("fetch", /** Serve the sync token separately from benchmark reads. */ async (url: string) => {
    if (url === "/api/ge/sync/token") return Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 });
    starts.push(url);
    return response ?? Response.json({ has_updates: false });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  /** Share the real provider and query cache for the lifetime of one benchmark visit. */
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}><ZeroReadProvider>{children}</ZeroReadProvider></QueryClientProvider>;
  }
  return { starts, wrapper: Wrapper };
}

it("shows the partial benchmark header without starting an owner summary GET before first complete", async () => {
  const { wrapper, starts } = benchmarkSummaryReader();
  const parent = zeroCustomBenchmark({ ownerId: sync.userId, visibility: "public", publishedAt: 1000, behindForks: undefined });
  const { result } = renderHook(/** Enable the summary only after the owner's header arrives. */ () => {
    const header = useZeroCustomBenchmark(parent.benchmarkId, true);
    const owner = typeof header === "object" && "ownerId" in header && header.ownerId === sync.userId;
    const summary = useBehindForksSummary(sync.userId, parent.benchmarkId, owner);
    return { name: owner ? header.name : undefined, summary };
  }, { wrapper });
  await awaitListenerCount(1);
  act(() => sync.listeners[0](parent, "unknown"));
  expect(result.current.name).toBe(parent.name);
  await awaitListenerCount(2);
  await act(async () => { sync.listeners[1]({ ...parent }, "unknown"); });
  expect(starts).toEqual([]);
  expect(result.current.summary.isPending).toBe(true);
  const answered = { ...parent, behindForks: { ownerId: sync.userId, hasUpdates: true } };
  act(() => sync.listeners[1](answered, "unknown"));
  expect(result.current.summary.data).toBeUndefined();
  act(() => sync.listeners[1](answered, "complete"));
  expect(result.current.summary.data).toBe(true);
  expect(starts).toEqual([]);
});

/** Mount only the owner's summary against a real provider, with the external view under test control. */
async function mountOwnerSummary(response?: Promise<Response>) {
  const { starts, wrapper } = benchmarkSummaryReader(response);
  const ownerId = sync.userId;
  const row = zeroCustomBenchmark({ ownerId, behindForks: { ownerId, hasUpdates: true } });
  const { benchmarkId } = row;
  const hook = renderHook(/** Expose the client for a real provider revocation. */ ({ id, enabled }) => ({
    summary: useBehindForksSummary(sync.userId, id, enabled),
    client: useZeroReadClient(),
    invalidate: useInvalidateZeroReadClient(),
  }), { wrapper, initialProps: { id: benchmarkId, enabled: true } });
  await awaitListenerCount(1);
  return { ...hook, row, starts, url: `/api/ge/custom-benchmarks/${benchmarkId}/behind-forks/summary` };
}

it("does not show the earlier true when the same benchmark becomes editable again", async () => {
  const { row, result, starts, rerender } = await mountOwnerSummary();
  const id = row.benchmarkId;
  act(() => sync.listeners[0](row, "complete"));
  expect(result.current.summary.data).toBe(true);
  rerender({ id, enabled: false });
  expect(sync.destroy).toHaveBeenCalledOnce();
  rerender({ id, enabled: true });
  await awaitListenerCount(2);
  const beforeDelivery = result.current.summary.data === true;
  act(() => sync.listeners[1]({ ...row, behindForks: undefined }, "unknown"));
  const duringPartial = result.current.summary.data === true;
  act(() => sync.listeners[1]({ ...row, behindForks: { ownerId: sync.userId, hasUpdates: false } }, "complete"));
  expect(result.current.summary.data).toBe(false);
  expect({ beforeDelivery, duringPartial, starts: starts.length }).toEqual({ beforeDelivery: false, duringPartial: false, starts: 0 });
});

it("does not repeat the earlier missing-child GET when the same benchmark becomes editable again", async () => {
  const { row, result, starts, rerender, url } = await mountOwnerSummary();
  const id = row.benchmarkId;
  const missing = { ...row, behindForks: undefined };
  await act(async () => { sync.listeners[0](missing, "complete"); });
  expect(starts).toEqual([url]);
  rerender({ id, enabled: false });
  expect(sync.destroy).toHaveBeenCalledOnce();
  rerender({ id, enabled: true });
  await awaitListenerCount(2);
  const beforeDelivery = result.current.summary.isPending;
  await act(async () => { sync.listeners[1]({ ...missing }, "unknown"); });
  const duringPartial = result.current.summary.isPending;
  act(() => sync.listeners[1](row, "complete"));
  expect(result.current.summary.data).toBe(true);
  expect(starts).toEqual([url]);
  expect({ beforeDelivery, duringPartial }).toEqual({ beforeDelivery: true, duringPartial: true });
});

it.each(["true", "missing"])("returns to a benchmark after a silent second view without reusing its earlier %s", async (prior) => {
  const { row, result, starts, rerender, url } = await mountOwnerSummary();
  const missing = { ...row, behindForks: undefined };
  await act(async () => { sync.listeners[0](prior === "true" ? row : missing, "complete"); });
  const expected = prior === "true" ? [] : [url];
  expect(starts).toEqual(expected);
  if (prior === "true") expect(result.current.summary.data).toBe(true);
  const otherId = "5d0c1e2f-0000-4000-8000-00000000c0df";
  rerender({ id: otherId, enabled: true });
  await awaitListenerCount(2);
  expect(result.current.summary.isPending).toBe(true);
  rerender({ id: row.benchmarkId, enabled: true });
  await awaitListenerCount(3);
  expect(sync.destroy).toHaveBeenCalledTimes(2);
  const before = result.current.summary.isPending;
  const earlierAction = result.current.summary.data === true;
  act(() => sync.listeners[0](row, "complete"));
  const afterFirst = result.current.summary.isPending;
  act(() => sync.listeners[1]({ ...row, benchmarkId: otherId }, "complete"));
  const afterSecond = result.current.summary.isPending;
  await act(async () => { sync.listeners[2](missing, "unknown"); });
  const partial = result.current.summary.isPending;
  const partialAction = result.current.summary.data === true;
  const reads = [...starts];
  act(() => sync.listeners[2]({ ...row, behindForks: { ownerId: sync.userId, hasUpdates: false } }, "complete"));
  expect(result.current.summary.data).toBe(false);
  expect({ before, afterFirst, afterSecond, partial, earlierAction, partialAction, reads }).toEqual({
    before: true, afterFirst: true, afterSecond: true, partial: true, earlierAction: false, partialAction: false, reads: expected,
  });
});

it("returns to a benchmark after a silent second view with the production key on the hook owner", async () => {
  const { wrapper, starts } = benchmarkSummaryReader();
  const ownerId = sync.userId;
  const row = zeroCustomBenchmark({ ownerId, behindForks: { ownerId, hasUpdates: true } });
  /** Match the detail view's React key while keeping the cache and provider mounted. */
  function Probe({ id }: { id: string }) {
    const summary = useBehindForksSummary(sync.userId, id, true);
    return <span data-testid="return">{summary.isPending ? "pending" : String(summary.data)}</span>;
  }
  const a = row.benchmarkId, b = "5d0c1e2f-0000-4000-8000-00000000c0df";
  const { rerender } = render(<Probe key={a} id={a} />, { wrapper });
  await awaitListenerCount(1);
  act(() => sync.listeners[0](row, "complete"));
  expect(screen.getByTestId("return")).toHaveTextContent("true");
  rerender(<Probe key={b} id={b} />);
  await awaitListenerCount(2);
  rerender(<Probe key={a} id={a} />);
  await awaitListenerCount(3);
  expect(screen.getByTestId("return")).toHaveTextContent("pending");
  act(() => sync.listeners[2]({ ...row, behindForks: undefined }, "unknown"));
  expect(screen.getByTestId("return")).toHaveTextContent("pending");
  act(() => sync.listeners[2]({ ...row, behindForks: { ownerId, hasUpdates: false } }, "complete"));
  expect(screen.getByTestId("return")).toHaveTextContent("false");
  expect(starts).toEqual([]);
});

it("starts a new summary when the benchmark consumer changes, preserving early header answers", async () => {
  const { wrapper } = benchmarkSummaryReader();
  const ownerId = sync.userId;
  const row = zeroCustomBenchmark({ ownerId, behindForks: { ownerId, hasUpdates: true } });
  const partial = { ...row, behindForks: undefined };
  const { result, rerender } = renderHook(/** Switch consumers without changing the benchmark. */ (summary: boolean) =>
    useZeroCustomBenchmark(row.benchmarkId, true, summary ? "behind-forks" : "header"), { wrapper, initialProps: false });
  await awaitListenerCount(1);
  act(() => sync.listeners[0](partial, "unknown"));
  expect(result.current).toBe(partial);
  rerender(true);
  await awaitListenerCount(2);
  expect(result.current).toBe(ZERO_PENDING);
  act(() => sync.listeners[1](row, "cached"));
  expect(result.current).toBe(ZERO_PENDING);
  act(() => sync.listeners[1](row, "complete"));
  expect(result.current).toBe(row);
  rerender(false);
  await awaitListenerCount(3);
  expect(result.current).toBe(ZERO_PENDING);
  act(() => sync.listeners[2](partial, "unknown"));
  expect(result.current).toBe(partial);
});

it.each(["withdrawal", "provider revocation"])("keeps a benchmark %s across a summary toggle until a new complete answer", async (reason) => {
  vi.useFakeTimers();
  try {
    const { wrapper } = benchmarkSummaryReader();
    const ownerId = sync.userId;
    const row = zeroCustomBenchmark({ ownerId, behindForks: { ownerId, hasUpdates: true } });
    const { result, rerender } = renderHook(/** Observe the revocation marker before REST fallback. */ (enabled: boolean) => ({
      answer: useZeroCustomBenchmark(row.benchmarkId, enabled, "behind-forks"),
      client: useZeroReadClient(),
      invalidate: useInvalidateZeroReadClient(),
    }), { wrapper, initialProps: true });
    await awaitListenerCount(1);
    act(() => sync.listeners[0](row, "complete"));
    expect(result.current.answer).toBe(row);
    if (reason === "withdrawal") act(() => sync.listeners[0](undefined, "complete"));
    else act(() => result.current.invalidate(result.current.client!));
    const revoked = result.current.answer;
    expect(revoked).toEqual({ zeroReadRevokedAt: expect.any(Number) });
    rerender(false);
    rerender(true);
    expect(result.current.answer).toEqual(revoked);
    if (reason === "provider revocation") await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await awaitListenerCount(2);
    act(() => sync.listeners[1](row, "cached"));
    expect(result.current.answer).toEqual(revoked);
    act(() => sync.listeners[1](row, "complete"));
    expect(result.current.answer).toBe(row);
  } finally {
    vi.useRealTimers();
  }
});

it.each(["missing", "null", "mismatch", "no parent"])("uses REST for the owner's complete benchmark answer with %s", async (kind) => {
  const { row, starts, url } = await mountOwnerSummary();
  const behindForks = kind === "mismatch" ? { ownerId: "other", hasUpdates: true } : kind === "null" ? null : undefined;
  act(() => sync.listeners[0]({ ...row, behindForks }, "cached"));
  expect(starts).toEqual([]);
  await act(async () => { sync.listeners[0](kind === "no parent" ? undefined : { ...row, behindForks }, "complete"); });
  expect(starts).toEqual([url]);
});

it("withdraws the benchmark update action and starts REST on a complete missing child even after a complete true", async () => {
  const response = Promise.withResolvers<Response>();
  const { row, result, starts, url } = await mountOwnerSummary(response.promise);
  act(() => sync.listeners[0](row, "complete"));
  expect(result.current.summary.data).toBe(true);
  expect(starts).toEqual([]);
  await act(async () => { sync.listeners[0]({ ...row, behindForks: undefined }, "complete"); });
  expect(starts).toEqual([url]);
  expect(result.current.summary.data).toBeUndefined();
  act(() => sync.listeners[0](row, "complete"));
  expect(result.current.summary.data).toBe(true);
  await act(async () => { response.resolve(Response.json({ has_updates: false })); });
  expect(result.current.summary.data).toBe(true);
  expect(starts).toEqual([url]);
});

it("keeps live benchmark updates across reconnects and uses REST on a complete withdrawal", async () => {
  const { row, result, starts, url } = await mountOwnerSummary();
  const clear = { ...row, behindForks: { ownerId: sync.userId, hasUpdates: false } };
  act(() => sync.listeners[0](clear, "complete"));
  expect(result.current.summary.data).toBe(false);
  act(() => sync.listeners[0](row, "complete"));
  act(() => connectTo("disconnected", "offline"));
  act(() => connectTo("connected"));
  act(() => sync.listeners[0](undefined, "unknown"));
  expect(result.current.summary.data).toBe(true);
  act(() => sync.listeners[0](clear, "complete"));
  expect(result.current.summary.data).toBe(false);
  expect(starts).toEqual([]);
  await act(async () => { sync.listeners[0](undefined, "complete"); });
  expect(starts).toEqual([url]);
  act(() => sync.listeners[0](row, "complete"));
  expect(result.current.summary.data).toBe(true);
});

it.each(["error", "disconnect", "revocation"])("lets %s interrupt the benchmark summary wait before first complete", async (reason) => {
  const { row, result, starts, url } = await mountOwnerSummary();
  const partial = { ...row, behindForks: undefined };
  act(() => sync.listeners[0](partial, "unknown"));
  expect(starts).toEqual([]);
  await act(async () => {
    if (reason === "error") sync.listeners[0](partial, "error");
    else if (reason === "disconnect") connectTo("disconnected", "offline");
    else result.current.invalidate(result.current.client!);
  });
  expect(starts).toEqual([url]);
  if (reason === "revocation") {
    act(() => sync.listeners[0](row, "complete"));
    expect(result.current.summary.data).not.toBe(true);
    expect(sync.destroy).toHaveBeenCalledOnce();
  }
});

it("uses REST without a benchmark replica", async () => {
  const { starts, wrapper } = benchmarkSummaryReader();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const { benchmarkId } = zeroCustomBenchmark();
  renderHook(/** Read with no sync client configured. */ () => useBehindForksSummary(sync.userId, benchmarkId, true), { wrapper });
  expect(starts).toEqual([`/api/ge/custom-benchmarks/${benchmarkId}/behind-forks/summary`]);
});

it("keeps the original benchmark summary deadline through repeated partial answers", async () => {
  vi.useFakeTimers();
  try {
    const { row, result, starts, url } = await mountOwnerSummary();
    act(() => sync.listeners[0](row, "cached"));
    await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 1); });
    act(() => sync.listeners[0]({ ...row, behindForks: undefined }, "unknown"));
    expect(result.current.summary.isPending).toBe(true);
    expect(starts).toEqual([]);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(starts).toEqual([url]);
    act(() => sync.listeners[0](row, "complete"));
    expect(result.current.summary.data).toBe(true);
  } finally {
    vi.useRealTimers();
  }
});

it("starts a new benchmark summary wait for each benchmark and viewer and detaches on disable", async () => {
  const { row, result, starts, rerender } = await mountOwnerSummary();
  act(() => sync.listeners[0](row, "complete"));
  expect(result.current.summary.data).toBe(true);
  const id = "5d0c1e2f-0000-4000-8000-00000000c0df";
  rerender({ id, enabled: true });
  await awaitListenerCount(2);
  const other = { ...row, benchmarkId: id, behindForks: undefined };
  act(() => sync.listeners[1](other, "unknown"));
  expect(result.current.summary.isPending).toBe(true);
  act(() => sync.listeners[1]({ ...row, benchmarkId: id }, "complete"));
  expect(result.current.summary.data).toBe(true);
  sync.userId = "bob";
  rerender({ id, enabled: true });
  await awaitListenerCount(3);
  act(() => sync.listeners[2]({ ...other, ownerId: "bob" }, "unknown"));
  expect(result.current.summary.isPending).toBe(true);
  rerender({ id, enabled: false });
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
  act(() => sync.listeners[2](other, "complete"));
  expect(starts).toEqual([]);
});

it("keeps a campaign detail pending until the replica answers, then returns the row", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the detail hook returns: pending, the row, rest, or revoked. */
  function Probe() {
    const detail = useZeroCampaign("c1", true);
    return <span data-testid="detail">{detail === ZERO_PENDING ? "pending" : detail === undefined ? "rest" : "campaignId" in detail ? detail.campaignId : "revoked"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await awaitListenerCount(1);
  expect(sync.listeners).toHaveLength(1);
  expect(sync.queries[0]).toEqual({ campaignId: "c1" });
  expect(screen.getByTestId("detail")).toHaveTextContent("pending");
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("rest");
  act(() => sync.listeners[0]({ campaignId: "c1", status: "open" }, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("c1");
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("revoked");
});

it("reads REST for a campaign detail that stays pending past the deadline", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
    /** Show whether the detail is still waiting or has gone to REST. */
    function Probe() {
      const detail = useZeroCampaign("c1", true);
      return <span data-testid="detail">{detail === ZERO_PENDING ? "pending" : detail === undefined ? "rest" : "row"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await awaitListenerCount(1);
    expect(sync.listeners).toHaveLength(1);
    expect(screen.getByTestId("detail")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 500); });
    expect(screen.getByTestId("detail")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.getByTestId("detail")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

it("keeps a campaign detail pending across cached unknown rows until first complete, then preserves reconnects and revocations", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show pending, rest, revoked, or campaignId:viewersCount. */
  function Probe({ id }: { id: string }) {
    const detail = useZeroCampaign(id, true);
    return (
      <span data-testid="detail">
        {detail === ZERO_PENDING ? "pending" : detail === undefined ? "rest" : "campaignId" in detail ? `${detail.campaignId}:${detail.viewers?.length ?? -1}` : "revoked"}
      </span>
    );
  }
  const view = render(<ZeroReadProvider><Probe id="c1" /></ZeroReadProvider>);
  await awaitListenerCount(1);
  expect(sync.listeners).toHaveLength(1);
  const cachedListRow = { campaignId: "c1", status: "open", setup: {}, starterMayEnd: true, viewers: [] };
  act(() => sync.listeners[0](cachedListRow, "unknown"));
  expect(screen.getByTestId("detail")).toHaveTextContent("pending");
  act(() => sync.listeners[0]({ ...cachedListRow, viewers: [{ campaignId: "c1", userId: "alice", contributorRef: "r1", groupIds: [], isStarter: true }] }, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("c1:1");
  // After first complete, reconnect/re-sync partial emissions keep the shown row.
  act(() => connectTo("disconnected", "offline"));
  expect(screen.getByTestId("detail")).toHaveTextContent("c1:1");
  act(() => connectTo("connected"));
  act(() => sync.listeners[0](undefined, "unknown"));
  expect(screen.getByTestId("detail")).toHaveTextContent("c1:1");
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("revoked");

  // Switching campaign id starts a fresh first-complete wait and cleans up the old listener.
  view.rerender(<ZeroReadProvider><Probe id="c2" /></ZeroReadProvider>);
  await awaitListenerCount(2);
  expect(sync.listeners).toHaveLength(2);
  expect(sync.unsubscribe).toHaveBeenCalledTimes(1);
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  act(() => sync.listeners[1]({ campaignId: "c2", status: "open", setup: {}, starterMayEnd: true, viewers: [] }, "unknown"));
  expect(screen.getByTestId("detail")).toHaveTextContent("pending");
  // Complete-empty after an unknown cached row falls back to REST (not revoked).
  act(() => sync.listeners[1](undefined, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("rest");

  // Switching viewer identity starts a fresh first-complete wait and still preserves legitimate missing-viewer complete rows.
  sync.userId = "bob";
  view.rerender(<ZeroReadProvider><Probe id="c2" /></ZeroReadProvider>);
  await awaitListenerCount(3);
  expect(sync.listeners).toHaveLength(3);
  act(() => sync.listeners[2]({ campaignId: "c2", status: "open", setup: {}, starterMayEnd: true, viewers: [] }, "unknown"));
  expect(screen.getByTestId("detail")).toHaveTextContent("pending");
  act(() => sync.listeners[2]({ campaignId: "c2", status: "open", setup: {}, starterMayEnd: true, viewers: [] }, "complete"));
  expect(screen.getByTestId("detail")).toHaveTextContent("c2:0");

  view.unmount();
  expect(sync.unsubscribe).toHaveBeenCalledTimes(3);
  expect(sync.destroy).toHaveBeenCalledTimes(3);
});

it("reads REST for a campaign detail whose cached unknown row stays incomplete past the deadline", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
    /** Show whether the detail is still waiting or has gone to REST. */
    function Probe() {
      const detail = useZeroCampaign("c1", true);
      return <span data-testid="detail">{detail === ZERO_PENDING ? "pending" : detail === undefined ? "rest" : "row"}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await awaitListenerCount(1);
    expect(sync.listeners).toHaveLength(1);
    act(() => sync.listeners[0]({ campaignId: "c1", status: "open", setup: {}, starterMayEnd: true, viewers: [] }, "unknown"));
    expect(screen.getByTestId("detail")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(ZERO_WAIT_DEADLINE_MS - 500); });
    expect(screen.getByTestId("detail")).toHaveTextContent("pending");
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.getByTestId("detail")).toHaveTextContent("rest");
  } finally {
    vi.useRealTimers();
  }
});

it("asks for the campaign cards on screen by id", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show which cards the hook returned. */
  function Probe() {
    const cards = useZeroCampaignCards(["c1", "c2"], true);
    return <span data-testid="cards">{Array.isArray(cards) ? cards.map((card) => card.campaignId).join(",") : "pending"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ campaignIds: ["c1", "c2"] });
  act(() => sync.listeners[0]([{ campaignId: "c1" }], "complete"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
});

it("keeps a list's rows through a disconnect and the reconnect's re-sync, until a complete answer replaces them (Q1)", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show which cards the hook returned. */
  function Probe() {
    const cards = useZeroCampaignCards(["c1"], true);
    return <span data-testid="cards">{Array.isArray(cards) ? cards.map((card) => card.campaignId).join(",") : "none"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ campaignId: "c1" }], "complete"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
  act(() => connectTo("disconnected", "offline"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  act(() => sync.listeners[1]([], "unknown"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1");
  act(() => sync.listeners[1]([{ campaignId: "c1" }, { campaignId: "c3" }], "complete"));
  expect(screen.getByTestId("cards")).toHaveTextContent("c1,c3");
});


it.each([[true, "a1"], [false, "pending"]])("with keepWhilePending %s, a new id reads %s until its own first complete answer", async (keep, between) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one id. */
  function Probe({ id }: { id: string }) {
    const rows = useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { keepWhilePending: keep });
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : Array.isArray(rows) ? rows.map((row) => row.jobId).join(",") : "rest"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent(between);
  // A partial answer for the new id proves nothing yet.
  act(() => sync.listeners[1]([], "unknown"));
  expect(screen.getByTestId("rows")).toHaveTextContent(between);
  act(() => sync.listeners[1]([{ jobId: "b1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("b1");
});

it.each([[true, "empty", "empty"], [false, "rest", "revoked"]])("with emptyIsAnswer %s, a complete empty answer reads %s first and %s after rows", async (answer, first, after) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one id. */
  function Probe() {
    const rows = useZeroRows<{ jobId: string }>("a", openRows, pickRow, true, { emptyIsAnswer: answer });
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : Array.isArray(rows) ? rows.map((row) => row.jobId).join(",") || "empty" : "revoked"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent(first);
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  // The last row going is an answer for a list, and a revocation for a read of something granted.
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent(after);
});

/** An empty answer is pending or an answer, so naming both is a type error rather than one policy silently winning. */
it("refuses to name both empty-answer policies", () => {
  // @ts-expect-error `emptyIsPending` and `emptyIsAnswer` cannot both be on.
  const both: NonNullable<Parameters<typeof useZeroRows>[4]> = { emptyIsPending: true, emptyIsAnswer: true };
  expect(both.keepWhilePending).toBeUndefined();
});

/** Show a hook's answer as the ids it holds or the word for what it returned instead. */
const shownRuns = (rows: unknown) => (rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : Array.isArray(rows) ? rows.map((row) => row.jobId).join(",") || "empty" : "revoked");

it("retires an earlier id's rows across a silent second id instead of showing them on return", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one id. */
  function Probe({ id }: { id: string }) {
    const rows = useZeroRows<{ jobId: string }>(id, openRows, pickRow, true);
    return <span data-testid="rows">{shownRuns(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
  view.rerender(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
  act(() => sync.listeners[2]([{ jobId: "a2" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a2");
});

it("keeps a keepWhilePending list's held rows across a brief undefined id", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one optional id. */
  function Probe({ id }: { id?: string }) {
    const rows = useZeroRows<{ jobId: string }>(id, openRows, pickRow, true, { keepWhilePending: true });
    return <span data-testid="rows">{shownRuns(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  view.rerender(<ZeroReadProvider><Probe id={undefined} /></ZeroReadProvider>);
  expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  view.rerender(<ZeroReadProvider><Probe id="b" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  act(() => sync.listeners[1]([{ jobId: "b1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("b1");
});

it("retires a non-keepWhilePending read after its id is briefly undefined", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one optional id. */
  function Probe({ id }: { id?: string }) {
    const rows = useZeroRows<{ jobId: string }>(id, openRows, pickRow, true);
    return <span data-testid="rows">{shownRuns(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  view.rerender(<ZeroReadProvider><Probe id={undefined} /></ZeroReadProvider>);
  expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  view.rerender(<ZeroReadProvider><Probe id="a" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
  act(() => sync.listeners[1]([{ jobId: "a2" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a2");
});

it("keeps a list's withdrawal marker across a disabled toggle until a complete answer replaces it", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one id while enabled or disabled. */
  function Probe({ enabled }: { enabled: boolean }) {
    const rows = useZeroRows<{ jobId: string }>("a", openRows, pickRow, enabled);
    return <span data-testid="rows">{shownRuns(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe enabled /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([{ jobId: "a1" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a1");
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("revoked");
  view.rerender(<ZeroReadProvider><Probe enabled={false} /></ZeroReadProvider>);
  expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  view.rerender(<ZeroReadProvider><Probe enabled /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent("revoked");
  act(() => sync.listeners[1]([{ jobId: "a2" }], "complete"));
  expect(screen.getByTestId("rows")).toHaveTextContent("a2");
});

it("opens the runs list by its args, answers an empty window, and holds the last window until a cursor's first answer", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const cursor = { jobId: "a2", submittedAt: 1, statusRank: 0, hasReward: false, bestReward: null };
  /** Show what the hook returns for the first window or the one after a cursor. */
  function Probe({ after }: { after?: boolean }) {
    return <span data-testid="runs">{shownRuns(useZeroRunList(after ? { scope: {}, start: cursor } : { scope: {} }, true))}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ scope: {} });
  expect(screen.getByTestId("runs")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([runRow("a1"), runRow("a2")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("a1,a2");
  view.rerender(<ZeroReadProvider><Probe after /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(sync.queries[1]).toEqual({ scope: {}, start: cursor });
  expect(screen.getByTestId("runs")).toHaveTextContent("a1,a2");
  act(() => sync.listeners[1]([runRow("b1")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("b1");
  act(() => sync.listeners[1]([], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("empty");
});

// Review finding (#1932), shown invalid: `object` is the type the test below already passes to these hooks on main, and `tsc --noEmit`
// over the web project is clean with it.
it.each([["list", (args: object) => useZeroRunList(args, true)], ["in-flight set", (args: object) => useZeroActiveRuns(args, true)]])(
  "holds the %s's rows through a change that keeps its submitter and shows none while another submitter's first answer loads", async (_name, read) => {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
    /** Show what the hook returns for one set of args. */
    function Probe({ args }: { args: object }) {
      return <span data-testid="runs">{shownRuns(read(args))}</span>;
    }
    const view = render(<ZeroReadProvider><Probe args={{ scope: {} }} /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([runRow("a1"), runRow("a2")], "complete"));
    expect(screen.getByTestId("runs")).toHaveTextContent("a1,a2");
    // Only mine checked: another submitter, so the rows held from everyone's runs are dropped.
    view.rerender(<ZeroReadProvider><Probe args={{ scope: {}, submittedBy: "u1" }} /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(2));
    expect(screen.getByTestId("runs")).toHaveTextContent("pending");
    act(() => sync.listeners[1]([runRow("m1")], "complete"));
    expect(screen.getByTestId("runs")).toHaveTextContent("m1");
    // The same submitter under another scope keeps the rows until its first answer.
    view.rerender(<ZeroReadProvider><Probe args={{ scope: { taskId: "t1" }, submittedBy: "u1" }} /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(3));
    expect(screen.getByTestId("runs")).toHaveTextContent("m1");
    act(() => sync.listeners[2]([runRow("m2")], "complete"));
    // Only mine cleared again.
    view.rerender(<ZeroReadProvider><Probe args={{ scope: { taskId: "t1" } }} /></ZeroReadProvider>);
    await waitFor(() => expect(sync.listeners).toHaveLength(4));
    expect(screen.getByTestId("runs")).toHaveTextContent("pending");
  });

it("answers an empty first window as no runs, where a read of one granted row would wait", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for a list that holds nothing. */
  function Probe() {
    return <span data-testid="runs">{shownRuns(useZeroRunList({ scope: {}, statuses: ["failed"] }, true))}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("empty");
});

it("opens the in-flight runs by their args and leaves REST the answer when it is given none", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for one scope, or for none a replica can take. */
  function Probe({ args }: { args?: { scope: { taskId: string } } }) {
    return <span data-testid="runs">{shownRuns(useZeroActiveRuns(args, true))}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  expect(screen.getByTestId("runs")).toHaveTextContent("rest");
  expect(sync.queries).toHaveLength(0);
  view.rerender(<ZeroReadProvider><Probe args={{ scope: { taskId: "t1" } }} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ scope: { taskId: "t1" } });
  act(() => sync.listeners[0]([runRow("r1"), runRow("r2")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("r1,r2");
  act(() => sync.listeners[0]([], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("empty");
});

it.each([["list", (args: object) => useZeroRunList(args, true)], ["in-flight set", (args: object) => useZeroActiveRuns(args, true)]])(
  "reads REST while a mounted replica cannot connect, and keeps the %s it showed through a disconnect", async (_name, read) => {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
    sync.connection = "connecting";
    sync.reason = "ConnectTimeout";
    /** Show what the hook returns while the replica cannot connect. */
    function Probe() {
      return <span data-testid="runs">{shownRuns(read({ scope: {} }))}</span>;
    }
    render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    expect(screen.getByTestId("runs")).toHaveTextContent("rest");
    act(() => connectTo("connected"));
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    act(() => sync.listeners[0]([runRow("a1")], "complete"));
    expect(screen.getByTestId("runs")).toHaveTextContent("a1");
    act(() => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("runs")).toHaveTextContent("a1");
  });

it("reads REST for a runs list only where no replica is mounted", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => { throw new Error("sync down"); }));
  /** Show what the hook returns while no replica can be mounted. */
  function Probe() {
    return <span data-testid="runs">{shownRuns(useZeroRunList({ scope: {} }, true))}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(screen.getByTestId("runs")).toHaveTextContent("rest"));
});

it("opens the searched runs by id, and opens nothing for none", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show what the hook returns for the ids a search names. */
  function Probe({ ids }: { ids: string[] }) {
    return <span data-testid="runs">{shownRuns(useZeroRunsByIds(ids, true).rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe ids={[]} /></ZeroReadProvider>);
  expect(screen.getByTestId("runs")).toHaveTextContent("rest");
  expect(sync.queries).toHaveLength(0);
  view.rerender(<ZeroReadProvider><Probe ids={["r1", "r2"]} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ jobIds: ["r1", "r2"] });
  act(() => sync.listeners[0]([runRow("r2"), runRow("r1")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent("r2,r1");
});

it("says a search's rows are held while new ids wait, and not once the new ids' complete answer lands", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show the rows the hook returns for the ids a search names and whether they are held. */
  function Probe({ ids }: { ids: string[] }) {
    const { rows, held } = useZeroRunsByIds(ids, true);
    return <span data-testid="runs">{`${shownRuns(rows)}${held ? " held" : ""}`}</span>;
  }
  const view = render(<ZeroReadProvider><Probe ids={["r1", "r2"]} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([runRow("r1"), runRow("r2")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent(/^r1,r2$/);
  view.rerender(<ZeroReadProvider><Probe ids={["r3", "r1", "r2"]} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("runs")).toHaveTextContent(/^r1,r2 held$/);
  act(() => sync.listeners[1]([runRow("r1"), runRow("r2")], "complete"));
  expect(screen.getByTestId("runs")).toHaveTextContent(/^r1,r2$/);
});

it("copies a stored run row's reward as null when the column is empty", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show the reward the hook returns for one run. */
  function Probe() {
    const { rows } = useZeroRunsByIds(["r1"], true);
    return <span data-testid="reward">{Array.isArray(rows) ? String(rows[0].bestReward) : "pending"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([runRow("r1")], "complete"));
  expect(screen.getByTestId("reward")).toHaveTextContent("null");
});

// The text zero-cache's checkClientSchema sends in a SchemaVersionNotSupported error (Zero 1.10).
const SKEW_MESSAGE = 'The "analysisFiles" table does not exist or is not one of the replicated tables: "comparison_reads","job_submissions","run_groups".';

it.each(["SchemaVersionNotSupported", "VersionNotSupported", "NewClientGroup"])("%s falls back to REST and retries without reloading the page", async (type) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  const reload = vi.fn();
  vi.stubGlobal("location", { reload });
  /** Show whether the replica answers or REST must. */
  function Probe() { return <span data-testid="files">{JSON.stringify(useZeroCampaignTasks("c1", true)) ?? "rest"}</span>; }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  const onUpdateNeeded = sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void;
  expect(onUpdateNeeded).toBeTypeOf("function");
  act(() => { onUpdateNeeded({ type, message: SKEW_MESSAGE }); });
  expect(reload).not.toHaveBeenCalled();
  expect(sync.close).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId("files")).toHaveTextContent("rest");
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
  expect(reload).not.toHaveBeenCalled();
});

it("a token refresh still in flight when skew drops the client waits for the 30-second retry", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let release: (() => void) | undefined;
  let calls = 0;
  vi.stubGlobal("fetch", vi.fn(async () => {
    calls += 1;
    if (calls === 2) await new Promise<void>((resolve) => { release = resolve; });
    return Response.json({ token: syncJwt("sync-jwt") });
  }));
  render(<ZeroReadProvider><span /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(release).toBeTypeOf("function"));
  const onUpdateNeeded = sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void;
  act(() => { onUpdateNeeded({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE }); });
  await act(async () => { release!(); await vi.advanceTimersByTimeAsync(1_000); });
  expect(sync.options).toHaveLength(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
});

it("a skew in the same batch as a revocation keeps the revocation boundary", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  let invalidateClient: ((client: never) => void) | undefined;
  let client: unknown;
  /** Expose the provider's invalidation and client, and show what a list hook returns. */
  function Probe() {
    const invalidate = useInvalidateZeroReadClient();
    const current = useZeroReadClient();
    useEffect(() => { invalidateClient = invalidate; client = current ?? client; });
    return <span data-testid="files">{JSON.stringify(useZeroCampaignTasks("c1", true)) ?? "rest"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(client).toBeDefined());
  const onUpdateNeeded = sync.options[0].onUpdateNeeded as (reason: { type: string; message: string }) => void;
  act(() => {
    invalidateClient!(client as never);
    onUpdateNeeded({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
  });
  expect(screen.getByTestId("files")).toHaveTextContent("zeroReadRevokedAt");
});

/** Show what a list hook returns: the replica's rows, a pending wait, REST, or a revocation. */
function TilesProbe() {
  const tiles = useZeroCampaignTasks("c1", true);
  return <span data-testid="tiles">{tiles === ZERO_PENDING ? "pending" : tiles === undefined ? "rest" : Array.isArray(tiles) ? tiles.map((tile) => tile.taskId).join(",") : "revoked"}</span>;
}

it("a list read holds one subscription to the replica's connection", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  // The read holds one subscription and the provider one, which records a failure no mounted read sees (STA-890).
  expect(sync.connectionListeners.size).toBe(2);
});

it("waits while the provider starts its replica, and reads REST once the start fails", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let fail: (() => void) | undefined;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((_, reject) => { fail = () => reject(new Error("sync down")); })));
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(fail).toBeTypeOf("function"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  await act(async () => { fail!(); });
  await waitFor(() => expect(screen.getByTestId("tiles")).toHaveTextContent("rest"));
});

it("waits for a connected replica's complete answer, and keeps the rows it showed through a reconnect (Q1)", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const tile = { campaignId: "c1", taskId: "t0", ordinal: 0, state: "open" };
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0]([], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => sync.listeners[0]([tile], "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
  act(() => connectTo("connecting", "AbruptClose"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  // The reconnect's re-sync answers partially first; the shown rows stay until a complete answer.
  act(() => sync.listeners[1]([], "unknown"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
});

it("waits through the replica's first connect attempt, and reads REST once an attempt fails", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  sync.connection = "connecting";
  render(<ZeroReadProvider><TilesProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(screen.getByTestId("tiles")).toHaveTextContent("pending");
  act(() => connectTo("connecting", "ConnectTimeout"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("rest");
});

it("keeps REST's answer when a failed replica connects, until Zero's first answer for the read (STA-313: the switch blanked the page)", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  sync.connection = "connecting";
  /** Show a display read's answer beside the list probe's. */
  function TaskProbe() {
    const task = useZeroTaskDisplay("task", true);
    return <span data-testid="task">{task === ZERO_PENDING ? "pending" : task === undefined ? "rest" : JSON.stringify(task)}</span>;
  }
  render(<ZeroReadProvider><TilesProbe /><TaskProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => connectTo("connecting", "ConnectTimeout"));
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("tiles")).toHaveTextContent("rest");
  expect(screen.getByTestId("task")).toHaveTextContent("rest");
  act(() => sync.listeners[1]([{ campaignId: "c1", taskId: "t0", ordinal: 0, state: "open" }], "complete"));
  act(() => sync.listeners[0]({ sourceRevision: "r1" }, "complete"));
  expect(screen.getByTestId("tiles")).toHaveTextContent("t0");
  expect(screen.getByTestId("task")).toHaveTextContent("r1");
});

/** Show a list read's answer for one id, enabled or not. */
function RowsProbe({ id = "a", enabled = true }: { id?: string; enabled?: boolean }) {
  return <span data-testid="rows">{shownRuns(useZeroRows<{ jobId: string }>(id, openRows, pickRow, enabled, {}))}</span>;
}

/** Render a list read whose replica fails its first attempt and then connects, as one that recovers does. */
async function renderRecovered(id = "a") {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  /** The replica token, one macrotask late as a slow mint is, so the race is the
   *  order every run takes: without the client wait below, these tests fail. */
  async function mint() {
    await new Promise((resolve) => setTimeout(resolve, 0));
    return Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 });
  }
  vi.stubGlobal("fetch", vi.fn(mint));
  sync.connection = "connecting";
  const view = render(<ZeroReadProvider><RowsProbe id={id} /></ZeroReadProvider>);
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
  await waitFor(() => expect(sync.options).toHaveLength(1));
  act(() => connectTo("connecting", "ConnectTimeout"));
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  return view;
}

it("still waits for a read that becomes enabled, since a disabled read's undefined is not REST answering", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const view = render(<ZeroReadProvider><RowsProbe enabled={false} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  view.rerender(<ZeroReadProvider><RowsProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
});

it("waits afresh for a new id rather than keeping the last id's REST answer", async () => {
  const view = await renderRecovered("a");
  view.rerender(<ZeroReadProvider><RowsProbe id="b" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(2));
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
});

it.each([
  ["a complete empty answer", [[[], "rest"]]],
  ["a withdrawal", [[[{ jobId: "a1" }], "a1"], [[], "revoked"]]],
] as const)("drops REST's hold at %s, so a viewer who lost the rows next waits and is never shown REST's", async (_, answers) => {
  await renderRecovered();
  for (const [rows, shown] of answers) {
    act(() => sync.listeners[0](rows, "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent(shown);
  }
  act(() => sync.listeners[0]([], "unknown"));
  expect(screen.getByTestId("rows")).toHaveTextContent("pending");
});

it("keeps REST through an Analyze board's empty first answer after a failed connect, until its parts land (an `emptyIsPending` read)", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  sync.connection = "connecting";
  /** Show what the board-parts hook returns for one board. */
  function BoardProbe() {
    const parts = useZeroBoardParts("b1", true);
    return <span data-testid="parts">{parts === ZERO_PENDING ? "pending" : parts === undefined ? "rest" : Array.isArray(parts) ? parts.map((p) => p.part).join(",") : "revoked"}</span>;
  }
  render(<ZeroReadProvider><BoardProbe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  act(() => connectTo("connecting", "ConnectTimeout"));
  expect(screen.getByTestId("parts")).toHaveTextContent("rest");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(screen.getByTestId("parts")).toHaveTextContent("rest");
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent("rest");
  act(() => sync.listeners[0]({ boardId: "b1", key: "user:u1", parts: [{ boardId: "b1", part: '["board"]', digest: "d", content: {} }] }, "complete"));
  expect(screen.getByTestId("parts")).toHaveTextContent('["board"]');
});

it("reads REST afresh once Zero reconnects under REST's hold, so a grant withdrawn during the outage is checked again", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  sync.connection = "connecting";
  const restBoard = vi.fn(async () => "board");
  /** Read board b1 over REST while its parts read gives REST the board, as the Analyze board does. */
  function BoardRest() {
    const parts = useZeroBoardParts("b1", true);
    useQuery({ queryKey: ["board", "b1"], queryFn: restBoard, enabled: parts === undefined, staleTime: 0 });
    return null;
  }
  render(<QueryClientProvider client={new QueryClient()}><ZeroReadProvider><BoardRest /></ZeroReadProvider></QueryClientProvider>);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  act(() => connectTo("connecting", "ConnectTimeout"));
  await waitFor(() => expect(restBoard).toHaveBeenCalledTimes(1));
  await act(async () => {});
  expect(restBoard).toHaveBeenCalledTimes(1);
  act(() => connectTo("connected"));
  await waitFor(() => expect(restBoard).toHaveBeenCalledTimes(2));
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](undefined, "complete"));
  await act(async () => {});
  expect(restBoard).toHaveBeenCalledTimes(2);
});

it("backs off a repeated schema skew: the second retry waits 60 s, not 30 s", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
    render(<ZeroReadProvider><span /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    /** Report a schema skew on the *index*th client the provider made. */
    const skew = (index: number) => (sync.options[index].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
    act(() => skew(0));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(2));
    act(() => skew(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(sync.options).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(3));
  } finally {
    vi.useRealTimers();
  }
});
it("starts the backoff over once a client has run a whole refresh interval unskewed", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
    render(<ZeroReadProvider><span /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    /** Report a schema skew on the *index*th client the provider made. */
    const skew = (index: number) => (sync.options[index].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
    act(() => skew(0));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(2));
    // The second client runs its four-minute refresh with no skew: it is healthy.
    await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
    act(() => skew(1));
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    await waitFor(() => expect(sync.options).toHaveLength(3));
  } finally {
    vi.useRealTimers();
  }
});

it("caps a long skew backoff at the longest delay a timer takes, so it never fires at once", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
    render(<ZeroReadProvider><span /></ZeroReadProvider>);
    await waitFor(() => expect(sync.options).toHaveLength(1));
    /** Report a schema skew on the *index*th client the provider made. */
    const skew = (index: number) => (sync.options[index].onUpdateNeeded as (reason: { type: string; message: string }) => void)({ type: "SchemaVersionNotSupported", message: SKEW_MESSAGE });
    // Seventeen skews in a row, each retry waiting twice the last; the eighteenth would wait past 2^31 - 1 ms.
    for (let n = 1; n <= 17; n++) {
      act(() => skew(n - 1));
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000 * 2 ** (n - 1)); });
      await waitFor(() => expect(sync.options).toHaveLength(n + 1));
    }
    act(() => skew(17));
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
    expect(sync.options).toHaveLength(18);
  } finally {
    vi.useRealTimers();
  }
});


it("waits for credential health repair, falls back at the deadline and accepts repaired rows", /** Exercise the real credential hook through committed replica deliveries. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return a token without scheduling renewal in this test. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render the hook's pending, REST and ready answers. */
  function Probe() {
    const rows = useZeroVaultCredentials("alice");
    return <span data-testid="vault-health">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : JSON.stringify(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** Wait for the materialized credential subscription. */ () => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries[0]).toEqual({ vaultCredentials: {} });
    vi.useFakeTimers();
    act(/** Deliver a legacy write whose health is awaiting repair. */ () => sync.listeners[0]([{ credentialId: "one", displayHealth: null }], "complete"));
    expect(screen.getByTestId("vault-health")).toHaveTextContent("pending");
    act(/** Remain pending until the existing one-shot deadline. */ () => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1));
    expect(screen.getByTestId("vault-health")).toHaveTextContent("pending");
    act(/** Let REST answer once the health wait expires. */ () => vi.advanceTimersByTime(1));
    expect(screen.getByTestId("vault-health")).toHaveTextContent("rest");
    act(/** Deliver the repair without another fetch or timer. */ () => sync.listeners[0]([{ credentialId: "one", displayHealth: "valid" }], "complete"));
    expect(screen.getByTestId("vault-health")).toHaveTextContent('"displayHealth":"valid"');
  } finally {
    view.unmount();
    vi.useRealTimers();
  }
});


it("bounds the initial live endpoint display wait and follows live updates", /** Exercise the real endpoint hook without a network cache. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Expose each endpoint hook answer. */
  function Probe() {
    const rows = useZeroVaultEndpoints("alice");
    return <span data-testid="vault-endpoints">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : JSON.stringify(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** Wait for the endpoint subscription. */ () => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries[0]).toEqual({ vaultEndpoints: {} });
    vi.useFakeTimers();
    act(/** Initial JSON is built after the source transaction. */ () => sync.listeners[0]([{ endpointId: "one", userId: "alice", revokedAt: null, display: null }], "complete"));
    expect(screen.getByTestId("vault-endpoints")).toHaveTextContent("pending");
    act(/** The shared one-shot deadline selects REST. */ () => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS));
    expect(screen.getByTestId("vault-endpoints")).toHaveTextContent("rest");
    act(/** A completed build replaces the fallback immediately. */ () => sync.listeners[0]([{ endpointId: "one", userId: "alice", revokedAt: null, display: { label: "ready" } }], "complete"));
    expect(screen.getByTestId("vault-endpoints")).toHaveTextContent('"label":"ready"');
    act(/** Disconnected replicas must stop answering. */ () => connectTo("disconnected"));
    expect(screen.getByTestId("vault-endpoints")).toHaveTextContent("rest");
    act(/** Restore the materialized subscription after reconnect. */ () => connectTo("connected"));
    act(/** An empty list is a complete endpoint answer. */ () => sync.listeners.at(-1)!([], "complete"));
    expect(screen.getByTestId("vault-endpoints")).toHaveTextContent("[]");
  } finally {
    view.unmount();
    vi.useRealTimers();
  }
});


it.each([false, true])("keeps a ready Vault mounted while a new endpoint display is built; existing=%s", /** A dirty stub must preserve the page's one-time connector state after an authoritative answer. */ async (existing) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the owner's replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Stand in for the Vault page's one-time relay configuration. */
  function ReadyVault({ answer }: { answer: string }) {
    const [connector, setConnector] = useState<string>();
    return <><button onClick={/** Save the create response only in page state. */ () => setConnector("one-time relay config")}>Create relay</button>
      <span>{connector}</span><span data-testid="endpoint-answer">{answer}</span></>;
  }
  const answers: unknown[] = [];
  /** Mount the Vault page only once its endpoint feed has answered. */
  function Probe() {
    const rows = useZeroVaultEndpoints(sync.userId);
    answers.push(rows);
    return Array.isArray(rows) ? <ReadyVault answer={JSON.stringify(rows)} /> : <span>{rows === ZERO_PENDING ? "pending" : "fallback"}</span>;
  }
  const ready = { endpointId: "one", userId: "alice", createdAt: 1, status: "connected", lastSeenAt: null,
    revokedAt: null, display: { label: "ready" } };
  const priorRows = existing ? [ready] : [];
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(/** Wait for the owner endpoint subscription. */ () => expect(sync.listeners).toHaveLength(1));
    act(/** An empty or populated complete answer establishes the page. */ () => sync.listeners[0](priorRows, "complete"));
    act(/** Simulate the once-only create response. */ () => screen.getByRole("button", { name: "Create relay" }).click());
    const stub = { ...ready, endpointId: "new", status: "pending", display: null };
    act(/** The source transaction precedes its asynchronous display build. */ () => sync.listeners[0]([...priorRows, stub], "complete"));
    expect(screen.getByText("one-time relay config")).toBeInTheDocument();
    expect(screen.getByTestId("endpoint-answer")).toHaveTextContent(JSON.stringify(priorRows));
    const answerWithStub = answers.at(-1);
    view.rerender(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    expect(answers.at(-1)).toBe(answerWithStub);
    act(/** The completed projection joins the same mounted page. */ () => sync.listeners[0]([...priorRows, { ...stub, display: { label: "new relay" } }], "complete"));
    expect(screen.getByText("one-time relay config")).toBeInTheDocument();
    expect(screen.getByTestId("endpoint-answer")).toHaveTextContent("new relay");
    sync.userId = "bob";
    view.rerender(<ZeroReadProvider><Probe /></ZeroReadProvider>);
    expect(screen.queryByText("one-time relay config")).not.toBeInTheDocument();
    await waitFor(/** The replacement owner gets a fresh materialized view. */ () => expect(sync.listeners.length).toBeGreaterThan(1));
    act(/** A new owner's initial dirty row still waits. */ () => sync.listeners.at(-1)!([{ ...stub, userId: "bob" }], "complete"));
    expect(screen.getByText("pending")).toBeInTheDocument();
  } finally {
    view.unmount();
  }
});


it("composes a canonical member page from the count and the keyset window", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** One member page, with its total, stored counts, readiness, viewer overrides, and next cursor. */
  function Probe() {
    const page = useZeroCanonicalMemberPage({ datasetId: "11111111-1111-4111-8111-111111111111", limit: 2 }, true);
    return <span data-testid="members">{JSON.stringify(page)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  const origin = { version: 1, latest_version: 2, can_update: false };
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  act(() => sync.listeners[0](2, "complete"));
  act(() => sync.listeners[1](0, "complete"));
  act(() => sync.listeners[2]([
    {
      ordinal: 0, taskId: "a", signedInRunCount: 2, signedInGradedTrialCount: 4,
      runReadiness: { runnable: true, admission: "accepted", reason: null },
      viewerCounts: new Set([{ key: "user:u1", runCount: 3, gradedTrialCount: 5 }]),
      forkFacts: { ready: true, sourceBenchmark: null, viewerOrigins: new Set([
        { viewerId: "alice", origin },
      ]) },
    },
    { ordinal: 1, taskId: "b", signedInRunCount: 0, signedInGradedTrialCount: 0, runReadiness: { runnable: true, admission: "accepted", reason: null }, viewerCounts: [] },
    { ordinal: 2, taskId: "c", signedInRunCount: 0, signedInGradedTrialCount: 0, runReadiness: { runnable: true, admission: "accepted", reason: null }, viewerCounts: [] },
  ], "complete"));
  await waitFor(() => expect(screen.getByTestId("members")).toHaveTextContent('"total":2'));
  expect(screen.getByTestId("members")).toHaveTextContent('"next":1');
  expect(screen.getByTestId("members")).toHaveTextContent('"signedInGradedTrialCount":4');
  expect(screen.getByTestId("members")).toHaveTextContent('"key":"user:u1"');
  expect(screen.getByTestId("members")).toHaveTextContent('"sourceBenchmark":null');
  expect(screen.getByTestId("members")).toHaveTextContent('"viewerOrigins":[{"viewerId":"alice","origin":{"version":1,"latest_version":2,"can_update":false}}]');
  origin.version = 99;
  view.rerender(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  expect(screen.getByTestId("members")).toHaveTextContent('"origin":{"version":1,');
});

it("holds a canonical member page until its open and keyed counts are both complete, then shows their sum", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt") })));
  const datasetId = "11111111-1111-4111-8111-111111111111";
  const query = { datasetId, limit: 2, q: "sort", domain: "Health", category: "Planning" };
  /** The page's total, or "waiting" while it has none. */
  function Probe() {
    const page = useZeroCanonicalMemberPage(query, true);
    return <span data-testid="total">{page && typeof page === "object" && "total" in page ? page.total : "waiting"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(3));
  expect(sync.queries).toEqual([{ ...query, part: "open" }, { ...query, part: "keyed" }, query]);
  const [open, keyed, rows] = sync.listeners;
  act(() => rows([{ ordinal: 0, taskId: "a" }], "complete"));
  act(() => open(5, "complete"));
  expect(screen.getByTestId("total")).toHaveTextContent("waiting");
  act(() => keyed(0, "unknown"));
  expect(screen.getByTestId("total")).toHaveTextContent("waiting");
  act(() => keyed(3, "complete"));
  expect(screen.getByTestId("total")).toHaveTextContent("8");
  act(() => open(4, "complete"));
  expect(screen.getByTestId("total")).toHaveTextContent("7");
});

it("keeps every plugin read's rows through a disconnect, since no live event keeps its REST read current", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Return the replica token. */ async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  /** Show how many rows each plugin hook answers, or that REST is to. */
  function Probe() {
    const reads = [useZeroPluginCards(true), useZeroPluginPicks(true), useZeroPluginSettings(true), useZeroPluginRoleSettings(true)];
    return <span data-testid="plugins">{reads.map((rows) => (Array.isArray(rows) ? rows.length : "none")).join(",")}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(4));
  act(() => { for (const listener of sync.listeners) listener([{ plugin: "run-analysis" }], "complete"); });
  expect(screen.getByTestId("plugins")).toHaveTextContent("1,1,1,1");
  act(() => connectTo("disconnected", "offline"));
  expect(screen.getByTestId("plugins")).toHaveTextContent("1,1,1,1");
});

it("offers REST for an initially missing source snapshot, decodes checks, and withdraws removed rows", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const request = vi.fn(async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 }));
  vi.stubGlobal("fetch", request);
  /** Show a source snapshot without any REST fallback. */
  function Probe() {
    const sources = useZeroPluginSources("alert-triage", true);
    return <span data-testid="sources">{JSON.stringify(sources) ?? "rest"}</span>;
  }
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  expect(sync.queries[0]).toEqual({ pluginSources: { plugin: "alert-triage" } });
  expect(screen.getByTestId("sources")).toHaveTextContent('"pending"');
  act(() => sync.listeners[0](undefined, "partial"));
  expect(screen.getByTestId("sources")).toHaveTextContent('"pending"');
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("sources")).toHaveTextContent("rest");
  act(() => sync.listeners[0]({ plugin: "alert-triage", revision: 1, view: { rows: "outdated shape" } }, "complete"));
  expect(screen.getByTestId("sources")).toHaveTextContent('"view":null');
  act(() => sync.listeners[0]({ plugin: "alert-triage", revision: 1, view: { rows: [{ values: { address: "sender@example.com" }, checks: [] }], needs_sign_in: false, sign_in: false } }, "complete"));
  expect(JSON.parse(screen.getByTestId("sources").textContent!)).toEqual({
    plugin: "alert-triage", revision: 1,
    view: { rows: [{ values: { address: "sender@example.com" }, checks: [] }], needs_sign_in: false, sign_in: false },
  });
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("sources")).toHaveTextContent("zeroReadRevokedAt");
  expect(screen.getByTestId("sources")).not.toHaveTextContent("sender@example.com");
  expect(request).toHaveBeenCalledTimes(1);
});

it("exports useZeroDisplay, DisplayView, ZeroRowsOptions, and UUID_PATTERN for external single-row reads", /** Verify private hooks can compose single-row Zero reads with live delivery and revocation. */ async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(/** Serve a valid sync token. */ async () => Response.json({ token: syncJwt("sync-jwt"), expires_at: 9999999999 })));
  const id = "00000000-0000-4000-8000-000000000010";
  expect(UUID_PATTERN.test(id)).toBe(true);
  expect(UUID_PATTERN.test("not-a-uuid")).toBe(false);
  const options: ZeroRowsOptions = { emptyIsAnswer: true, fallbackOnDisconnect: true, read: "private.probe" };
  expect(options.read).toBe("private.probe");

  /** Exercise `useZeroDisplay` through an external caller shape. */
  function Probe() {
    const materialize = useCallback(/** Materialize a synthetic private single-row query. */ (zero: Parameters<Parameters<typeof useZeroDisplay>[1]>[0]) =>
      zero.materialize({ privateProbe: id } as never) as unknown as DisplayView, []);
    const row = useZeroDisplay(id, materialize, true, "private.probe", true);
    return <span data-testid="probe">{isZeroRevoked(row) ? "revoked" : JSON.stringify(row) ?? "rest"}</span>;
  }

  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(/** Wait for the materialized listener to subscribe. */ () => expect(sync.listeners).toHaveLength(1));
  act(/** Deliver a complete private row. */ () => sync.listeners[0]({ probeId: id, label: "ok" }, "complete"));
  expect(screen.getByTestId("probe")).toHaveTextContent('{"probeId":"00000000-0000-4000-8000-000000000010","label":"ok"}');
  act(/** Withdraw the row to simulate revocation. */ () => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("probe")).toHaveTextContent("revoked");
});
