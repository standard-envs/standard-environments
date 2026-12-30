import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, isZeroRevoked, useZeroJudgeSources } from "./zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { queries: { ...queriesModule.queries, judgeSources: { own: () => "own judges" } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

const CLEAR = [{ userId: "alice", dirtyVersion: null, cardsVersion: null, judgeSources: [{ sourceId: "claude-code" }], verdicts: [] }];

/** Display the reader's answer: its first source, or why it has none. */
function Probe() {
  const rows = useZeroJudgeSources("alice");
  const text = rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest"
    : isZeroRevoked(rows) ? ("rebuilding" in rows && rows.rebuilding ? "rebuilding" : "withdrawn")
      : rows[0]?.judgeSources[0]?.sourceId;
  return <span data-testid="judges">{text}</span>;
}

/** Mount the reader under a connected replica. */
async function mount() {
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await act(async () => { for (let i = 0; i < 10; i += 1) await Promise.resolve(); });
  return view;
}

beforeEach(/** Serve a sync token on a clock the test moves. */ () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  vi.useFakeTimers({ now: 1_000 });
});
afterEach(/** Drop the replica and the clock. */ () => { resetSync(); vi.useRealTimers(); });

it("withdraws the sources a mark hides, waits for the rebuild, then takes its rows", async () => {
  const view = await mount();
  try {
    expect(sync.queries[0]).toBe("own judges");
    expect(screen.getByTestId("judges")).toHaveTextContent("pending");
    act(() => sync.listeners[0](CLEAR, "complete"));
    expect(screen.getByTestId("judges")).toHaveTextContent("claude-code");
    act(() => sync.listeners[0]([], "complete"));
    expect(screen.getByTestId("judges")).toHaveTextContent("rebuilding");
    act(() => sync.listeners[0](CLEAR, "complete"));
    expect(screen.getByTestId("judges")).toHaveTextContent("claude-code");
  } finally { view.unmount(); }
});

it("stops waiting for a rebuild at the deadline and still reports the withdrawal", async () => {
  const view = await mount();
  try {
    act(() => sync.listeners[0](CLEAR, "complete"));
    act(() => sync.listeners[0]([], "complete"));
    act(() => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1));
    expect(screen.getByTestId("judges")).toHaveTextContent("rebuilding");
    act(() => vi.advanceTimersByTime(1));
    expect(screen.getByTestId("judges")).toHaveTextContent("withdrawn");
  } finally { view.unmount(); }
});

it("leaves the read to REST while the replica is disconnected", async () => {
  const view = await mount();
  try {
    act(() => sync.listeners[0](CLEAR, "complete"));
    act(() => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("judges")).toHaveTextContent("rest");
  } finally { view.unmount(); }
});
