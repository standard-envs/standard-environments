import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING, ZERO_WAIT_DEADLINE_MS } from "./zero-connection";
import { ZeroReadProvider, useZeroTaskFacets } from "./zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);
afterEach(resetSync);

const DATASET = "58000000-0000-4000-8000-000000000008";

/** The listener registered for the facet query, once the provider has mounted it. */
function facetListener(): (...args: unknown[]) => void {
  const index = sync.queries.findIndex((query) => query !== null && typeof query === "object" && "taskFacets" in query);
  const listener = sync.listeners[index];
  if (!listener) throw new Error("facet listener missing");
  return listener;
}

it("keeps an unknown or cached first result pending until a complete group list arrives", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Display the facet reader's pending or complete answer. */
  function Probe() {
    const { rows } = useZeroTaskFacets({ datasetId: DATASET, field: "domain" }, true);
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : JSON.stringify(rows)}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(() => expect(sync.queries).toContainEqual({ taskFacets: { datasetId: DATASET, field: "domain" } }));
    const listener = facetListener();
    act(() => listener([], "unknown"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => listener([{ count: 2, domain: "auth" }], "cached"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => listener([{ count: 2, domain: "auth" }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":2');
    act(() => listener([{ count: 9, domain: "ops" }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":9');
    expect(screen.getByTestId("rows")).not.toHaveTextContent('"count":2');
  } finally { view.unmount(); }
});

it("keeps the counts it showed when the replica disconnects", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Display the facet groups, or that the hook has given the read back to REST. */
  function Probe() {
    const { rows } = useZeroTaskFacets({ datasetId: DATASET, field: "domain" }, true);
    return <span data-testid="rows">{Array.isArray(rows) ? JSON.stringify(rows) : "rest"}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(() => expect(sync.queries).toContainEqual({ taskFacets: { datasetId: DATASET, field: "domain" } }));
    act(() => facetListener()([{ count: 4, domain: "auth" }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":4');
    act(() => connectTo("disconnected", "offline"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":4');
  } finally { view.unmount(); }
});

it("asks REST once an errored facet query stays unanswered past the deadline", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Display whether Zero is still pending or asks the caller to use REST. */
  function Probe() {
    const { rows } = useZeroTaskFacets({ datasetId: DATASET, field: "category" }, true);
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : "rows"}</span>;
  }
  vi.useFakeTimers();
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await act(async () => { for (let i = 0; i < 10; i += 1) await Promise.resolve(); });
    const listener = facetListener();
    act(() => listener([], "error"));
    expect(screen.getByTestId("rows")).toHaveTextContent("pending");
    act(() => vi.advanceTimersByTime(ZERO_WAIT_DEADLINE_MS));
    expect(screen.getByTestId("rows")).toHaveTextContent("rest");
  } finally { view.unmount(); vi.useRealTimers(); }
});

it("forwards the other filter and holds the previous counts while the narrowed query loads", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("sync-jwt") })));
  /** Render the facet reader with an optional domain filter for category counts. */
  function Probe({ domain }: { domain?: string }) {
    const { rows, held } = useZeroTaskFacets({ datasetId: DATASET, field: "category", ...(domain ? { domain } : {}) }, true);
    return <span data-testid="rows">{rows === ZERO_PENDING ? "pending" : rows === undefined ? "rest" : JSON.stringify({ rows, held })}</span>;
  }
  const view = render(<ZeroReadProvider><Probe /></ZeroReadProvider>);
  try {
    await waitFor(() => expect(sync.queries).toContainEqual({ taskFacets: { datasetId: DATASET, field: "category" } }));
    act(() => facetListener()([{ count: 73, category: "Analysis & Reasoning" }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":73');
    expect(screen.getByTestId("rows")).toHaveTextContent('"held":false');

    view.rerender(<ZeroReadProvider><Probe domain="Law & Public Policy" /></ZeroReadProvider>);
    await waitFor(() => expect(sync.queries).toContainEqual({
      taskFacets: { datasetId: DATASET, field: "category", domain: "Law & Public Policy" },
    }));
    // Keeps the previous counts mounted as held while the narrowed Zero query is still loading.
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":73');
    expect(screen.getByTestId("rows")).toHaveTextContent('"held":true');
    const narrowedListener = sync.listeners[sync.queries.length - 1];
    act(() => narrowedListener?.([{ count: 69, category: "Analysis & Reasoning" }], "complete"));
    expect(screen.getByTestId("rows")).toHaveTextContent('"count":69');
    expect(screen.getByTestId("rows")).toHaveTextContent('"held":false');
  } finally { view.unmount(); }
});
