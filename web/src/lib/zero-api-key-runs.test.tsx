import { act, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { ZERO_PENDING } from "./zero-connection";
import { useZeroApiKeyRuns, ZeroReadProvider, type ZeroApiKeyRuns } from "./zero-reads";
import { connectTo, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", async () => {
  const { queriesModule } = await import("./zero-reads.test-support");
  return { queries: { ...queriesModule.queries, apiKeys: { ...queriesModule.queries.apiKeys,
    runs: vi.fn((args) => ({ apiKeyRuns: args })),
  } } };
});
vi.mock("@rocicorp/zero", async () => (await import("./zero-reads.test-support")).zeroModule);
afterEach(resetSync);

/** Show the named key's display answer without reading REST. */
function Probe({ prefix = "one", enabled = true }: { prefix?: string; enabled?: boolean }) {
  const answer = useZeroApiKeyRuns(prefix, enabled);
  return <span data-testid="answer">{answer === ZERO_PENDING ? "pending" : JSON.stringify(answer) ?? "unavailable"}</span>;
}

/** Keep the provider mounted through query and owner changes. */
function View(props: { prefix?: string; enabled?: boolean }) {
  return <ZeroReadProvider><Probe {...props} /></ZeroReadProvider>;
}

/** Start a mocked in-memory client whose only request is its sync token. */
async function mount(props: { prefix?: string; enabled?: boolean } = {}) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetch = vi.fn<typeof globalThis.fetch>(async () => Response.json({ token: syncJwt("sync-jwt") }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<View {...props} />);
  await waitFor(() => expect(sync.options).toHaveLength(1));
  return { view, fetch };
}

/** The key anchor and stored summary fields delivered by the production query. */
function anchor(prefix: string, runId?: string, callCount = 1): ZeroApiKeyRuns {
  return { prefix, userId: "alice", label: "laptop", workflowId: null, createdAt: 1, lastUsedAt: null, expiresAt: null, revokedAt: null,
    runs: runId ? [{ userId: "alice", seKeyPrefix: prefix, runId, hasSession: true, callCount,
      promptTokens: 0, promptTokensKnown: callCount, completionTokens: 0, completionTokensKnown: callCount,
      cacheReadTokens: 0, cacheReadTokensKnown: callCount, cacheWriteTokens: 0, cacheWriteTokensKnown: callCount,
      costUsd: 0, costUsdKnown: callCount, startedAt: null, endedAt: null }] : [] };
}

it("subscribes only when expanded and releases the subscription on collapse", async () => {
  const { view, fetch } = await mount({ enabled: false });
  expect(sync.queries).toHaveLength(0);
  view.rerender(<View />);
  expect(sync.queries).toEqual([{ apiKeyRuns: { prefix: "one" } }]);
  expect(screen.getByTestId("answer")).toHaveTextContent("pending");
  act(() => sync.listeners[0](anchor("one", "first", 1), "complete"));
  expect(screen.getByTestId("answer")).toHaveTextContent('"callCount":1');
  act(() => sync.listeners[0](anchor("one", "first", 2), "complete"));
  expect(screen.getByTestId("answer")).toHaveTextContent('"callCount":2');
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe("/api/ge/sync/token");
  view.rerender(<View enabled={false} />);
  expect(sync.destroy).toHaveBeenCalledTimes(1);
  expect(screen.getByTestId("answer")).toHaveTextContent("unavailable");
});

it("clears a withdrawn or unknown anchor while preserving active-empty results", async () => {
  await mount();
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("answer")).toHaveTextContent("unavailable");
  act(() => sync.listeners[0](anchor("one"), "complete"));
  expect(screen.getByTestId("answer")).toHaveTextContent('"runs":[]');
  act(() => sync.listeners[0](undefined, "complete"));
  expect(screen.getByTestId("answer")).toHaveTextContent("zeroReadRevokedAt");
  expect(screen.getByTestId("answer")).not.toHaveTextContent('"runs"');
});

it("never displays the former key or owner's private rows after a scope switch", async () => {
  const { view } = await mount();
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](anchor("one", "alice-private"), "complete"));
  view.rerender(<View prefix="two" />);
  expect(screen.getByTestId("answer")).not.toHaveTextContent("alice-private");
  act(() => sync.listeners[0](anchor("one", "late-private"), "complete"));
  expect(screen.getByTestId("answer")).not.toHaveTextContent("late-private");
  act(() => sync.listeners[1](anchor("two", "second-private"), "complete"));
  sync.userId = "bob";
  view.rerender(<View prefix="two" />);
  expect(screen.getByTestId("answer")).not.toHaveTextContent("second-private");
  await waitFor(() => expect(sync.options).toHaveLength(2));
});

it("shows unavailable without a replica and never requests a REST runs endpoint", () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "");
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<View />);
  expect(screen.getByTestId("answer")).toHaveTextContent("unavailable");
  expect(fetch).not.toHaveBeenCalled();
});

it("clears cached figures immediately when the replica disconnects", async () => {
  await mount();
  await waitFor(() => expect(sync.listeners).toHaveLength(1));
  act(() => sync.listeners[0](anchor("one", "private-run"), "complete"));
  expect(screen.getByTestId("answer")).toHaveTextContent("private-run");
  act(() => connectTo("disconnected"));
  expect(screen.getByTestId("answer")).toHaveTextContent("unavailable");
  expect(screen.getByTestId("answer")).not.toHaveTextContent("private-run");
});
