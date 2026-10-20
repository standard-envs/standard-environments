import { useEffect } from "react";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { comparisonRow, COMPARISON_BENCHMARK } from "./zero-comparison.test-support";
import { useZeroComparison } from "./zero-comparison";
import { ZeroReadProvider, useInvalidateZeroReadClient, useZeroReadClient, useZeroTaskDisplay, useZeroTrialDisplay } from "./zero-reads";

const sync = vi.hoisted(() => ({ options: [] as Record<string, unknown>[], connect: vi.fn(), close: vi.fn(), rejectors: [] as (() => void)[] }));
vi.mock("@/lib/identity", () => ({ useIdentity: () => ({ identity: { userId: "alice" } }) }));
vi.mock("../../../services/zero/src/schema", () => ({ schema: {} }));
vi.mock("../../../services/zero/src/queries", () => ({ queries: {
  tasks: { display: (args: unknown) => ({ kind: "task", args }) },
  trials: { display: (args: unknown) => ({ kind: "trial", args }) },
  comparisons: { page: (args: unknown) => ({ kind: "comparison", args }) },
} }));
vi.mock("@rocicorp/zero", () => ({
  Zero: class {
    private listeners = new Set<(state: { name: string }) => void>();
    private state = { name: "connected" };
    private instance: number;
    connection = { connect: sync.connect, state: {
      get current() { return { name: "connected" }; },
      subscribe: (listener: (state: { name: string }) => void) => { this.listeners.add(listener); return () => { this.listeners.delete(listener); }; },
    } };
    /** Retain the provider's constructed instances and credential identities. */
    constructor(options: Record<string, unknown>) { sync.options.push(options); this.instance = sync.options.length; }
    /** Deliver cached private rows, as existing task and trial views do before denial. */
    materialize(query: { kind: string; args: Parameters<typeof comparisonRow>[0] }) {
      return { addListener: (listener: (row: unknown) => void) => {
        listener(query.kind === "comparison" ? comparisonRow(query.args) : { sourceRevision: `private-${query.kind}-${this.instance}` });
        return () => {};
      }, destroy() {} };
    }
    /** Notify connection observers without removing cached materialized data. */
    close() { sync.close(); this.state = { name: "closed" }; for (const listener of this.listeners) listener(this.state); return Promise.resolve(); }
  },
}));

/** Observe all display lanes under the actual provider when comparison renewal loses authorization. */
function Probe() {
  const client = useZeroReadClient();
  const invalidate = useInvalidateZeroReadClient();
  useEffect(() => { if (client) sync.rejectors.push(() => invalidate(client)); }, [client, invalidate]);
  const task = useZeroTaskDisplay("task", true);
  const trial = useZeroTrialDisplay("trial", "agent/trajectory.json", true);
  const comparison = useZeroComparison({ benchmarkId: COMPARISON_BENCHMARK });
  return <><output data-testid="task">{JSON.stringify(task)}</output><output data-testid="trial">{JSON.stringify(trial)}</output><output data-testid="comparison">{JSON.stringify(comparison)}</output></>;
}

afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); sync.options.length = 0; sync.rejectors.length = 0; sync.connect.mockClear(); sync.close.mockClear(); });

it.each([401, 403, 404])("invalidates all provider consumers when comparison renewal returns %s", async (status) => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  let tokens = 0;
  let freshCredential!: (response: Response) => void;
  const fetcher = vi.fn(async (input: string) => input.endsWith("/sync/token")
    ? ++tokens === 1 ? Response.json({ token: "first-credential" }) : new Promise<Response>((resolve) => { freshCredential = resolve; })
    : new Response(null, { status: tokens === 1 ? status : 204 }));
  vi.stubGlobal("fetch", fetcher);
  render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  await waitFor(() => expect(screen.getByTestId("task")).toHaveTextContent("private-task"));
  expect(screen.getByTestId("trial")).toHaveTextContent("private-trial");
  expect(screen.getByTestId("comparison")).toHaveTextContent("Synced private benchmark");
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
  expect(screen.getByTestId("task")).toHaveTextContent("zeroReadRevokedAt");
  expect(screen.getByTestId("task")).not.toHaveTextContent("private-task");
  expect(screen.getByTestId("trial")).toHaveTextContent("zeroReadRevokedAt");
  expect(screen.getByTestId("trial")).not.toHaveTextContent("private-trial");
  expect(screen.getByTestId("comparison")).not.toHaveTextContent("Synced private benchmark");
  await waitFor(() => expect(JSON.parse(screen.getByTestId("comparison").textContent ?? "{}").fallbackReady).toBe(true));
  expect(sync.connect).not.toHaveBeenCalled();
  expect(tokens).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  expect(tokens).toBe(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(4 * 60_000); });
  expect(tokens).toBe(2);
  expect(screen.getByTestId("task")).toHaveTextContent("zeroReadRevokedAt");
  await act(async () => { freshCredential(Response.json({ token: "fresh-credential" })); });
  await waitFor(() => expect(sync.options).toHaveLength(2));
  await waitFor(() => expect(screen.getByTestId("task")).toHaveTextContent("private-task-2"));
  expect(screen.getByTestId("trial")).toHaveTextContent("private-trial-2");
  expect(sync.connect).not.toHaveBeenCalled();
  act(() => sync.rejectors[0]());
  expect(screen.getByTestId("task")).toHaveTextContent("private-task-2");
  expect(screen.getByTestId("comparison")).toHaveTextContent("Synced private benchmark");
  expect(tokens).toBe(2);
});
