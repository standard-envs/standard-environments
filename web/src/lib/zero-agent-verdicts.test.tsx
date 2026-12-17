import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, useZeroAgentVerdicts } from "./zero-reads";
import { resetSync, sync, syncJwt } from "./zero-reads.test-support";
import { beacons } from "@/test/beacons";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { queries: { ...queriesModule.queries, agentVerdicts: { list: (args: unknown) => ({ verdicts: args }) } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);
afterEach(resetSync);

// Review finding (PR #3475): each test title documents its callback, as in the Zero handler tests.
it("waits for the first committed build and accepts a built empty roster", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Display the reader's pending or complete answer. */
  function Probe() {
    const rows = useZeroAgentVerdicts("alice", true);
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : JSON.stringify(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries[0]).toEqual({ verdicts: { plugin: true } });
    act(() => sync.listeners[0]([], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => sync.listeners[0]([{ userId: "alice", dirtyVersion: "building", verdicts: [] }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => sync.listeners[0]([{ userId: "alice", dirtyVersion: null, verdicts: [] }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"verdicts":[]');
  } finally { view.unmount(); }
});

it.each([
  { label: "absent", marker: [] },
  { label: "dirty", marker: [{ userId: "alice", dirtyVersion: "building", verdicts: [] }] },
])("falls back to REST when the first verdict marker stays $label past the deadline", async ({ marker }) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Display whether Zero is still pending or asks the caller to use REST. */
  function Probe() {
    const rows = useZeroAgentVerdicts("alice", false);
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : JSON.stringify(rows)}</span>;
  }
  vi.useFakeTimers();
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await act(async () => { for (let i = 0; i < 10; i += 1) await Promise.resolve(); });
    expect(sync.listeners).toHaveLength(1);
    act(() => sync.listeners[0](marker, "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS - 1));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => vi.advanceTimersByTime(1));
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  } finally { view.unmount(); vi.useRealTimers(); }
});


it("reports why the verdict read uses REST when Zero is disabled", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  window.history.pushState({}, "", "/settings?section=plugins");
  /** Mount the real verdict reader on the plugin page. */
  function Probe() { useZeroAgentVerdicts("alice", true); return null; }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(() => expect(beacons()).toContainEqual({
      kind: "fallback", path: "/settings", view: "plugins", read: "agentVerdicts.list", reason: "no-url",
    }));
  } finally { view.unmount(); }
});
