import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ZERO_PENDING } from "./zero-connection";
import { ZeroReadProvider, useZeroAgentVerdicts } from "./zero-reads";
import { resetSync, sync } from "./zero-reads.test-support";
import { beacons } from "@/test/beacons";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { queries: { ...queriesModule.queries, agentVerdicts: { list: (args: unknown) => ({ verdicts: args }) } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);
afterEach(resetSync);

it("waits for the first committed build and accepts a built empty roster", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: "sync-jwt" })));
  /** Display the reader's pending or complete answer. */
  function Probe() {
    const rows = useZeroAgentVerdicts("alice", true);
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : JSON.stringify(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(() => expect(sync.listeners).toHaveLength(1));
    expect(sync.queries[0]).toEqual({ verdicts: { plugin: true } });
    act(() => sync.listeners[0]([{ userId: "alice", dirtyVersion: "building", verdicts: [] }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => sync.listeners[0]([{ userId: "alice", dirtyVersion: null, verdicts: [] }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"verdicts":[]');
  } finally { view.unmount(); }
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
