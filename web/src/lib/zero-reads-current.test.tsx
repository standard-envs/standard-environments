import { useCallback } from "react";
import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import * as api from "@/data/client";
import { useVault } from "@/data/hooks";
import { installFakeEventSource, liveWrapper } from "./live-events.test-support";
import { ZERO_PENDING } from "./zero-connection";
import { ZeroReadProvider, useZeroDisplay, useZeroOrganizationBalance, useZeroTrialDisplay, useZeroVaultOptions, type DisplayView } from "./zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", /** Name the Vault and balance queries beside the shared mocked builders. */ async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { ...queriesModule, queries: { ...queriesModule.queries, vault: {
    credentials: vi.fn(/** Identify the owner credential query. */ (args) => ({ vaultCredentials: args })),
    endpoints: vi.fn(/** Identify the owner endpoint query. */ (args) => ({ vaultEndpoints: args })),
    options: vi.fn(/** Identify the deployment options query. */ (args) => ({ vaultOptions: args })),
  }, charges: { balance: vi.fn(/** Identify the organization balance query. */ (args) => ({ balance: args })) } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

afterEach(() => { vi.useRealTimers(); resetSync(); });

const ORG = "0b7a3c2e-1d4f-4a5b-8c6d-7e8f9a0b1c2d";
/** The deployment's one options row as `vault.options` replicates it, labelled by *version*. */
const optionsRow = (version: string) => ({ id: "deployment", options: [{ provider: "openai", label: version, kinds: ["api_key"], delivery: "env" }], displayFacts: {} });

/** Call `useZeroDisplay` with disconnect fallback for a synthetic keyed record. */
function useFallbackDisplay(id: string) {
  const materialize = useCallback(
    /** Materialize one keyed synthetic display query. */
    (zero: Parameters<Parameters<typeof useZeroDisplay>[1]>[0]) =>
      zero.materialize({ fallbackProbe: { id } } as never) as unknown as DisplayView,
    [id],
  );
  return useZeroDisplay(id, materialize, true, "fallback.probe", true);
}

/** One disconnect-aware display read: its query, its hook, a stored row at a version, and the version an answer shows. */
type Read = { name: string; query: unknown; useRead: () => unknown; row: (version: string) => unknown; version: (row: never) => string };
const READS: Read[] = [
  { name: "vault.options", query: { vaultOptions: {} }, useRead: () => useZeroVaultOptions(true), row: optionsRow,
    version: (row: { options: { label: string }[] }) => row.options[0].label },
  { name: "fallback.probe", query: { fallbackProbe: { id: "acme" } }, useRead: () => useFallbackDisplay("acme"),
    row: (version) => ({ id: "acme", name: version }), version: (row: { name: string }) => row.name },
  { name: "charges.balance", query: { balance: { organizationId: ORG } }, useRead: () => useZeroOrganizationBalance(ORG, true),
    row: (version) => ({ organizationId: ORG, plan: version, balanceCents: 100 }), version: (row: { plan: string }) => row.plan },
];

/** What a read gives the page: REST, pending, a withdrawal, or the version of the row it shows. */
function shown(read: Pick<Read, "version">, answer: unknown): string {
  if (answer === undefined) return "rest";
  if (answer === ZERO_PENDING) return "pending";
  if (answer && typeof answer === "object" && "zeroReadRevokedAt" in answer) return "withdrawn";
  return read.version(answer as never);
}

/** Show what *read* returns, under the test id "read". */
function Probe({ read }: { read: Read }) {
  return <span data-testid="read">{shown(read, read.useRead())}</span>;
}

/** The text a probe shows now. */
const reading = () => screen.getByTestId("read").textContent;

/** Answer each token mint with the next of *replies*, the last one repeating. */
function mints(...replies: (() => Response)[]) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  let call = 0;
  vi.stubGlobal("fetch", vi.fn(async () => replies[Math.min(call++, replies.length - 1)]()));
}
/** A mint reply naming the permission-list generation its token was minted under. */
const minted = (token: string, generation = 4) => () => Response.json({ token: syncJwt(token), expires_at: 9999999999, permissions_generation: generation });

/** Fail the client's connect attempt with no reader mounted, then start Zero 1.12's retry, which clears the reason. */
function failUnobserved() {
  act(() => connectTo("connecting", "AbruptClose"));
  act(() => connectTo("connecting"));
}

it("shows REST's Vault options at once on a return after a failure no reader saw, and keeps them through a cached partial until Zero's complete answer", async () => {
  mints(minted("sync-jwt"));
  installFakeEventSource();
  const rest = vi.spyOn(api, "fetchCredentialOptions").mockResolvedValue([{ provider: "openai", label: "from REST", kinds: ["api_key"], delivery: "env" }] as never);
  vi.spyOn(api, "fetchCredentials").mockResolvedValue([]);
  vi.spyOn(api, "fetchStoredCredentialUsage").mockResolvedValue([]);
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  const { Wrapper, client } = liveWrapper();
  /** The Credentials section: the option labels the Vault shows. */
  function Credentials() {
    const vault = useVault("alice", { credentialOptions: true });
    return <span data-testid="read">{vault.resources.credentialOptions?.map((option) => option.label).join(",") || "none"}</span>;
  }
  /** Settings: Credentials, or Profile with no Vault reader, under one provider. */
  const Settings = ({ credentials }: { credentials: boolean }) => <ZeroReadProvider>{credentials ? <Credentials /> : <span>profile</span>}</ZeroReadProvider>;
  const view = render(<Settings credentials />, { wrapper: Wrapper });
  try {
    await waitFor(() => expect(sync.views.some((v) => JSON.stringify(v.query) === JSON.stringify({ vaultOptions: {} }) && v.listeners.length)).toBe(true));
    act(() => listenerOf({ vaultOptions: {} })(optionsRow("old"), "complete"));
    expect(reading()).toBe("old");
    view.rerender(<Settings credentials={false} />);
    failUnobserved();
    view.rerender(<Settings credentials />);
    // waitFor's 1 s limit is under the 3 s deadline, so REST must answer without waiting it out.
    await waitFor(() => expect(reading()).toBe("from REST"));
    expect(rest).toHaveBeenCalled();
    act(() => connectTo("connected"));
    await waitFor(() => expect(sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify({ vaultOptions: {} }))).toHaveLength(2));
    act(() => listenerOf({ vaultOptions: {} })(optionsRow("old"), "unknown"));
    expect(reading()).toBe("from REST");
    act(() => listenerOf({ vaultOptions: {} })(optionsRow("new"), "complete"));
    expect(reading()).toBe("new");
  } finally {
    view.unmount();
    client.clear();
  }
});

it.each(READS.filter((read) => read.name !== "vault.options"))("$name answers REST at once on a return after a failure no reader saw, until its complete answer", async (read) => {
  mints(minted("sync-jwt"));
  /** The read's page, or another page that leaves the provider mounted. */
  const Page = ({ mounted }: { mounted: boolean }) => <ZeroReadProvider>{mounted ? <Probe read={read} /> : <span>profile</span>}</ZeroReadProvider>;
  const view = render(<Page mounted />);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("old"), "complete"));
  expect(reading()).toBe("old");
  view.rerender(<Page mounted={false} />);
  failUnobserved();
  view.rerender(<Page mounted />);
  expect(reading()).toBe("rest");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.views).toHaveLength(3));
  act(() => listenerOf(read.query)(read.row("old"), "unknown"));
  expect(reading()).toBe("rest");
  act(() => listenerOf(read.query)(read.row("new"), "complete"));
  expect(reading()).toBe("new");
});

it.each(READS)("$name never shows a cached row before its first complete answer", async (read) => {
  mints(minted("sync-jwt"));
  render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("old"), "unknown"));
  expect(reading()).toBe("pending");
  act(() => listenerOf(read.query)(read.row("new"), "complete"));
  expect(reading()).toBe("new");
});

/** The trial display: a read that takes partial answers, so the withdrawal rule is shown on a read outside the disconnect-aware three. */
const TRIAL: Read = { name: "trials.display", query: { trialId: "t1", artifactPath: "agent/trajectory.json" },
  useRead: () => useZeroTrialDisplay("t1", "agent/trajectory.json", true), row: (version) => ({ sourceRevision: version }),
  version: (row: { sourceRevision: string }) => row.sourceRevision };

it.each([READS[0], TRIAL])("$name stays withdrawn through a partial row, until a complete one", async (read) => {
  mints(minted("sync-jwt"));
  render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("granted"), "complete"));
  expect(reading()).toBe("granted");
  act(() => listenerOf(read.query)(undefined, "complete"));
  expect(reading()).toBe("withdrawn");
  act(() => listenerOf(read.query)(read.row("granted"), "unknown"));
  expect(reading()).toBe("withdrawn");
  act(() => listenerOf(read.query)(read.row("regranted"), "complete"));
  expect(reading()).toBe("regranted");
});

it("keeps a non-listener-scoped display row across a disabled toggle until its complete answer", async () => {
  mints(minted("sync-jwt"));
  /** Show the trial display while it is enabled or disabled. */
  function TrialProbe({ enabled }: { enabled: boolean }) {
    return <span data-testid="read">{shown(TRIAL, useZeroTrialDisplay("t1", "agent/trajectory.json", enabled))}</span>;
  }
  const view = render(<ZeroReadProvider><TrialProbe enabled /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(TRIAL.query)(TRIAL.row("v1"), "complete"));
  expect(reading()).toBe("v1");
  view.rerender(<ZeroReadProvider><TrialProbe enabled={false} /></ZeroReadProvider>);
  expect(reading()).toBe("rest");
  view.rerender(<ZeroReadProvider><TrialProbe enabled /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(3));
  expect(reading()).toBe("v1");
  act(() => listenerOf(TRIAL.query)(TRIAL.row("v2"), "complete"));
  expect(reading()).toBe("v2");
});

it("shows a new viewer no cached row of the last one's, and ignores the last viewer's late answer", async () => {
  const read = READS[0];
  mints(minted("sync-jwt"));
  const view = render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  const alice = listenerOf(read.query);
  act(() => alice(read.row("alice"), "complete"));
  expect(reading()).toBe("alice");
  sync.userId = "bob";
  view.rerender(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(4));
  act(() => listenerOf(read.query)(read.row("alice"), "unknown"));
  expect(reading()).toBe("pending");
  act(() => alice(read.row("alice late"), "complete"));
  expect(reading()).toBe("pending");
  act(() => listenerOf(read.query)(read.row("bob"), "complete"));
  expect(reading()).toBe("bob");
});

it("shows a same-user role change's new client no cached row before its complete answer", async () => {
  const read = READS[0];
  mints(minted("sync-jwt"));
  // The account shell keys its provider by role, so a role change mounts a new provider and client.
  const view = render(<ZeroReadProvider key="member"><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("as member"), "complete"));
  view.rerender(<ZeroReadProvider key="admin"><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(4));
  expect(sync.close).toHaveBeenCalledTimes(1);
  act(() => listenerOf(read.query)(read.row("as member"), "unknown"));
  expect(reading()).toBe("pending");
  act(() => listenerOf(read.query)(read.row("as admin"), "complete"));
  expect(reading()).toBe("as admin");
});

it.each(READS)("$name keeps REST from a failed refresh through the next client's cached partial, until its complete answer", async (read) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  mints(minted("first"), () => new Response(null, { status: 503 }), minted("retried"));
  render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("old"), "complete"));
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(reading()).toBe("rest"));
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
  await waitFor(() => expect(sync.views).toHaveLength(4));
  act(() => listenerOf(read.query)(read.row("old"), "unknown"));
  expect(reading()).toBe("rest");
  act(() => listenerOf(read.query)(read.row("new"), "complete"));
  expect(reading()).toBe("new");
});

it("keeps the client and its rows when the viewer's permission list moves, and withdraws at once what the new grant drops", async () => {
  const read = READS[0];
  mints(minted("first", 4), minted("second", 5));
  render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("granted"), "complete"));
  act(() => listenerOf({ viewer: {} })({ userId: "alice", displayScrubGeneration: 0, permissionsGeneration: 5 }, "complete"));
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("second") }));
  expect(sync.options).toHaveLength(1);
  expect(reading()).toBe("granted");
  act(() => listenerOf(read.query)(undefined, "complete"));
  expect(reading()).toBe("withdrawn");
});

it("keeps the client and its rows through an ordinary refresh under the same list", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  const read = READS[0];
  mints(minted("first"), minted("refreshed"));
  render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("granted"), "complete"));
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  await waitFor(() => expect(sync.connect).toHaveBeenCalledWith({ auth: syncJwt("refreshed") }));
  expect(sync.options).toHaveLength(1);
  expect(reading()).toBe("granted");
});

it.each(READS)("$name treats a reconnect's first complete absence as a withdrawal marker", async (read) => {
  mints(minted("sync-jwt"));
  render(<ZeroReadProvider><Probe read={read} /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf(read.query)(read.row("granted"), "complete"));
  expect(reading()).toBe("granted");
  act(() => connectTo("disconnected", "offline"));
  expect(reading()).toBe("rest");
  act(() => connectTo("connected"));
  await waitFor(() => expect(sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify(read.query))).toHaveLength(2));
  act(() => listenerOf(read.query)(undefined, "complete"));
  expect(reading()).toBe("withdrawn");
});

it("does not show a display read's earlier row after a silent second key", async () => {
  mints(minted("sync-jwt"));
  /** One display row with only the fields this probe reads. */
  const probeRow = (name: string) => ({ id: "acme", name });
  /** Show one disconnect-aware display read as its name or the shared state word. */
  function FallbackProbe({ id }: { id: string }) {
    const detail = useFallbackDisplay(id);
    const text = detail === undefined ? "rest" : detail === ZERO_PENDING ? "pending"
      : detail && typeof detail === "object" && "zeroReadRevokedAt" in detail ? "withdrawn" : (detail as { name?: string }).name ?? "";
    return <span data-testid="org">{text}</span>;
  }
  const view = render(<ZeroReadProvider><FallbackProbe id="acme" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views).toHaveLength(2));
  act(() => listenerOf({ fallbackProbe: { id: "acme" } })(probeRow("acme-old"), "complete"));
  expect(screen.getByTestId("org")).toHaveTextContent("acme-old");
  view.rerender(<ZeroReadProvider><FallbackProbe id="beta" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify({ fallbackProbe: { id: "beta" } }))).toHaveLength(1));
  expect(screen.getByTestId("org")).toHaveTextContent("pending");
  view.rerender(<ZeroReadProvider><FallbackProbe id="acme" /></ZeroReadProvider>);
  await waitFor(() => expect(sync.views.filter((v) => JSON.stringify(v.query) === JSON.stringify({ fallbackProbe: { id: "acme" } }))).toHaveLength(2));
  expect(screen.getByTestId("org")).toHaveTextContent("pending");
  act(() => listenerOf({ fallbackProbe: { id: "acme" } })(probeRow("acme-new"), "complete"));
  expect(screen.getByTestId("org")).toHaveTextContent("acme-new");
});
