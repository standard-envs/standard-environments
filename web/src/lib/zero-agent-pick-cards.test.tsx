import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, isZeroRevoked, useZeroAgentPickCards } from "./zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { queries: { ...queriesModule.queries, agentPickCards: { own: () => "own cards" } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);

const CLEAN = [{ userId: "alice", dirtyVersion: null, cards: [{ userId: "alice", harness: "codex", card: {} }] }];

/** Display the reader's answer: its first card's harness and arrival, or why it has none. */
function Probe() {
  const rows = useZeroAgentPickCards("alice", true);
  const text = rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : isZeroRevoked(rows) ? "revoked"
    : `${rows[0]?.cards[0]?.harness} at ${rows[0]?.arrivedAt}`;
  return <span data-testid="cards">{text}</span>;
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

it("waits for a clean marker, then leaves the read to REST at the deadline", async () => {
  const view = await mount();
  try {
    expect(sync.queries[0]).toBe("own cards");
    act(() => sync.listeners[0]([], "complete"));
    act(() => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1));
    expect(screen.getByTestId("cards")).toHaveTextContent("pending");
    act(() => vi.advanceTimersByTime(1));
    expect(screen.getByTestId("cards")).toHaveTextContent("rest");
  } finally { view.unmount(); }
});

it("takes cards a mark hides as pending, never revoked, and dates each landing", async () => {
  const view = await mount();
  try {
    act(() => sync.listeners[0](CLEAN, "complete"));
    expect(screen.getByTestId("cards")).toHaveTextContent("codex at 1000");
    act(() => sync.listeners[0]([], "complete"));
    expect(screen.getByTestId("cards")).toHaveTextContent("pending");
    act(() => vi.advanceTimersByTime(500));
    act(() => sync.listeners[0](CLEAN, "complete"));
    expect(screen.getByTestId("cards")).toHaveTextContent("codex at 1500");
  } finally { view.unmount(); }
});

it("leaves the read to REST while the replica is disconnected", async () => {
  const view = await mount();
  try {
    act(() => sync.listeners[0](CLEAN, "complete"));
    act(() => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("cards")).toHaveTextContent("rest");
  } finally { view.unmount(); }
});

it("keeps the cards' date when a card mark alone re-sends the marker row", async () => {
  const view = await mount();
  try {
    act(() => sync.listeners[0](CLEAN, "complete"));
    act(() => vi.advanceTimersByTime(500));
    // Zero edits the marker row and keeps its `cards` array; a later GET must stay newer than these cards.
    act(() => sync.listeners[0]([{ ...CLEAN[0], cardsVersion: "mark" }], "complete"));
    expect(screen.getByTestId("cards")).toHaveTextContent("codex at 1000");
    act(() => sync.listeners[0]([{ ...CLEAN[0], cards: [{ userId: "alice", harness: "goose", card: {} }] }], "complete"));
    expect(screen.getByTestId("cards")).toHaveTextContent("goose at 1500");
  } finally { view.unmount(); }
});
