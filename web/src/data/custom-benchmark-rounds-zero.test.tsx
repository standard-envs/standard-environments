import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { CustomBenchmarkRounds } from "@/components/custom-benchmark-rounds";
import { createQueryClient } from "@/lib/query-client";
import { ZERO_WAIT_DEADLINE_MS } from "@/lib/zero-connection";
import { useInvalidateZeroReadClient, useZeroReadClient, ZeroReadProvider } from "@/lib/zero-reads";
import { connectTo, listenerOf, resetSync, sync, syncJwt } from "@/lib/zero-reads.test-support";
import { roundsPageWire, roundWire } from "./custom-benchmark-rounds.test-support";
import * as api from "./custom-benchmark-rounds-client";
import { CustomBenchmarkRequestError } from "./custom-benchmarks-client";

vi.mock("@/lib/identity", /** Supply the viewer for both the token and the display. */ async () => (await import("@/lib/zero-reads.test-support")).identityModule);
vi.mock("@rocicorp/zero", /** Keep the query builders and drive the materialized views. */ async (original) => ({
  ...await original<typeof import("@rocicorp/zero")>(), ...(await import("@/lib/zero-reads.test-support")).zeroModule,
}));
vi.mock("../../../services/zero/src/queries", /** Label both rounds listeners with their selection. */ async (original) => {
  const actual = await original<typeof import("../../../services/zero/src/queries")>();
  return { ...actual, queries: { ...actual.queries, customBenchmarks: {
    ...actual.queries.customBenchmarks, rounds: /** Name the subscribed benchmark. */ (args: unknown) => ({ customRounds: args }),
    authorizedRounds: /** Name the benchmark of the audience read. */ (args: unknown) => ({ authorizedRounds: args }),
  } } };
});

const benchmarkId = roundsPageWire([]).benchmark_id;
const groupId = roundWire().group_id;

/** The complete, unfiltered response stored alongside the version. */
function grant(score?: number) {
  const items = score === undefined ? [] : [roundWire({ score })];
  return {
    benchmarkId, key: "audience:signed_in", pageVersion: crypto.randomUUID(),
    answer: {
      ...roundsPageWire(items, [{ group_id: groupId, failed_trials: 2 }]),
      limit: Math.max(1, items.length), scores_stale: false, scores_updating: true,
    },
  };
}

/** The same answer stored for the signed-in viewer as the benchmark's owner, or for another audience. */
function audienceGrant(score: number, audience: { priority: number; key: string; organizationId: string | null } = { priority: 1, key: `user:${sync.userId}`, organizationId: null }) {
  return { ...grant(score), ...audience };
}

/** Allow REST completion and the resulting query notification to reach the tab. */
async function step(event?: () => void, ms = 1) {
  await act(/** Run the update before flushing the timers it schedules. */ async () => { event?.(); });
  await act(/** Flush query notifications. */ async () => { await vi.advanceTimersByTimeAsync(ms); });
}

/** Trigger the same provider withdrawal as a refused request. */
function Revoke() {
  const client = useZeroReadClient();
  const invalidate = useInvalidateZeroReadClient();
  return <button disabled={!client} onClick={/** Drop this client. */ () => client && invalidate(client)}>Revoke</button>;
}

/** Mount the real provider and tab with individually releasable GETs. */
async function open() {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date", "performance"] });
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  vi.stubGlobal("fetch", /** Mint a token for the active test viewer. */ async () => Response.json({ token: syncJwt("rounds") }));
  const replies: Array<(page: api.CustomBenchmarkRoundsPage) => void> = [];
  const get = vi.spyOn(api, "fetchCustomBenchmarkRounds").mockImplementation(
    /** Keep the promise resolvable after abort to exercise a late response. */
    () => new Promise((resolve) => { replies.push(resolve); }),
  );
  const client = createQueryClient();
  /** Render the active account and selection. */
  const tree = (id: string) => (
    <QueryClientProvider client={client}><ZeroReadProvider>
      <Revoke />
      <CustomBenchmarkRounds devUserId={sync.userId} benchmarkId={id} />
    </ZeroReadProvider></QueryClientProvider>
  );
  const view = render(tree(benchmarkId));
  await step();
  /** Resolve an outstanding REST request with an empty page. */
  const answer = (index: number) => step(() => replies[index]({
    total: 0, items: [], scoresStale: false, scoresUpdating: false, unattributedFailures: new Map(),
  }));
  return { get, answer, select: /** Change benchmark without replacing the provider. */ (id: string) => view.rerender(tree(id)) };
}

/** Feed one update on the most recent matching listener. */
function deliver(row: unknown, type = "complete", id = benchmarkId) {
  return step(() => listenerOf({ customRounds: { benchmarkId: id } })(row, type));
}

/** Feed one update on the audience read's most recent listener. */
function deliverAuthorized(row: unknown, type = "complete", id = benchmarkId) {
  return step(() => listenerOf({ authorizedRounds: { benchmarkId: id } })(row, type));
}

afterEach(/** Remove provider and browser fakes. */ () => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  resetSync();
});

it("uses complete empty and populated grants, then cancels a withdrawn page's GET on regrant", { timeout: 1000 }, /** A late GET must not displace a new grant. */ async () => {
  const { get, answer } = await open();
  expect(get).not.toHaveBeenCalled();
  await deliverAuthorized(undefined);
  await deliver(grant());
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
  expect(screen.getByText(/2 failed trials/)).toBeVisible();
  await deliver(grant(0.875));
  expect(screen.getByText(/0\.875 ★ best/)).toBeVisible();
  expect(screen.getByText("Scores are still updating.")).toBeVisible();
  expect(get).not.toHaveBeenCalled();
  await deliver(undefined);
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  await deliver(grant(0.123));
  expect(get.mock.calls[0][1]?.aborted).toBe(true);
  await answer(0);
  expect(screen.getByText(/0\.123 ★ best/)).toBeVisible();
  await deliver(undefined);
  expect(screen.queryByText(/No scored runs yet/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
  await answer(1);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
});

it("waits through cached and partial rows and discards older REST on an invalid replacement", { timeout: 1000 }, /** A malformed row ends grant ownership. */ async () => {
  const { get, answer } = await open();
  await deliver(grant(0.9), "cached");
  await deliver(grant(0.9), "unknown");
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).not.toHaveBeenCalled();
  await step(undefined, ZERO_WAIT_DEADLINE_MS);
  expect(get).toHaveBeenCalledTimes(1);
  await answer(0);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
  await deliver(grant(0.5));
  expect(screen.getByRole("table")).toBeVisible();
  await deliver({ ...grant(0.8), pageVersion: "old" });
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.queryByText(/No scored runs yet/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
  await answer(1);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
});

it("uses one fresh read offline and waits for a complete grant on reconnect", { timeout: 1000 }, /** Retired views must stay silent. */ async () => {
  const { get, answer } = await open();
  await deliver(grant(0.5));
  const previous = listenerOf({ customRounds: { benchmarkId } });
  await step(() => connectTo("disconnected"));
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  await answer(0);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
  await step(() => connectTo("connected"));
  await step(() => previous(grant(0.75), "complete"));
  await deliver(grant(0.75), "cached");
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  await deliver(grant(0.625));
  expect(screen.getByText(/0\.625 ★ best/)).toBeVisible();
  await step(() => screen.getByText("Revoke").click());
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.queryByText(/No scored runs yet/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
});

it("retires obsolete listeners and requests across benchmark and account switches", { timeout: 1000 }, /** Keep outstanding reads with their original viewer and scope. */ async () => {
  const { get, answer, select } = await open();
  await deliverAuthorized(undefined);
  await deliver(grant(0.5));
  const previous = listenerOf({ customRounds: { benchmarkId } });
  await deliver(undefined);
  await deliver(grant(0.5), "cached");
  expect(screen.queryByRole("table")).toBeNull();
  const other = crypto.randomUUID();
  await step(() => select(other));
  expect(get.mock.calls[0][1]?.aborted).toBe(true);
  await step(() => previous(grant(0.75), "complete"));
  await answer(0);
  expect(screen.getByText("loading…")).toBeVisible();
  await deliverAuthorized(undefined, "complete", other);
  await deliver(undefined, "complete", other);
  expect(get.mock.calls[1][0]).toBe(other);
  sync.userId = "bob";
  await step(() => select(other));
  expect(get.mock.calls[1][1]?.aborted).toBe(true);
  await answer(1);
  expect(screen.getByText("loading…")).toBeVisible();
  await deliverAuthorized(undefined, "complete", other);
  await deliver(undefined, "complete", other);
  expect(get).toHaveBeenCalledTimes(3);
  await answer(2);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
});

it("rechecks a refused benchmark before showing a restored grant", { timeout: 1000 }, /** Keep the refusal until the server lifts it. */ async () => {
  const { get, answer } = await open();
  get.mockRejectedValueOnce(new CustomBenchmarkRequestError("Access lost", 403));
  await deliverAuthorized(undefined);
  await deliver(undefined);
  expect(screen.getByRole("alert")).toHaveTextContent("Access lost");
  await deliver(grant(0.875));
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
  await answer(0);
  expect(screen.getByText(/0\.875 ★ best/)).toBeVisible();
});

it("waits for the audience read before asking the server about a private benchmark", { timeout: 1000 }, /** An empty public read alone is no answer. */ async () => {
  const { get } = await open();
  await deliver(undefined);
  expect(get).not.toHaveBeenCalled();
  await deliverAuthorized(undefined);
  expect(get).toHaveBeenCalledTimes(1);
});

it("shows a private benchmark's audience answer with no GET and replaces it only after a checked read", { timeout: 1000 }, /** Follow one share through revoke and regrant. */ async () => {
  const { get, answer } = await open();
  const shared = { priority: 3, key: `bench:${benchmarkId}`, organizationId: null };
  await deliver(undefined);
  await deliverAuthorized(audienceGrant(0.875, shared), "cached");
  expect(screen.queryByRole("table")).toBeNull();
  await deliverAuthorized(audienceGrant(0.875, shared));
  expect(screen.getByText(/0\.875 ★ best/)).toBeVisible();
  expect(get).not.toHaveBeenCalled();
  await deliverAuthorized(undefined);
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  await deliverAuthorized(audienceGrant(0.25, shared));
  expect(get.mock.calls[0][1]?.aborted).toBe(true);
  await answer(0);
  expect(screen.getByText(/0\.250 ★ best/)).toBeVisible();
  get.mockRejectedValueOnce(new CustomBenchmarkRequestError("Access lost", 403));
  await deliverAuthorized(undefined);
  expect(screen.getByRole("alert")).toHaveTextContent("Access lost");
  await deliverAuthorized(audienceGrant(0.5, shared));
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(3);
  await answer(1);
  expect(screen.getByText(/0\.500 ★ best/)).toBeVisible();
});

it.each([true, false])("prefers the signed-in answer whichever arrives first (%s)", { timeout: 1000 }, /** Both arrival orders end on one page. */ async (publicFirst) => {
  const { get } = await open();
  if (publicFirst) await deliver(grant(0.75));
  await deliverAuthorized(audienceGrant(0.25));
  if (!publicFirst) await deliver(grant(0.75));
  expect(screen.getByText(/0\.750 ★ best/)).toBeVisible();
  expect(screen.queryByText(/0\.250/)).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it("moves between public and private with no GET and hides the withdrawn page meanwhile", { timeout: 1000 }, /** The replacement may arrive after the withdrawal. */ async () => {
  const { get } = await open();
  await deliver(grant(0.75));
  await deliver(undefined);
  expect(screen.queryByRole("table")).toBeNull();
  expect(screen.getByText("loading…")).toBeVisible();
  await deliverAuthorized(audienceGrant(0.25));
  expect(screen.getByText(/0\.250 ★ best/)).toBeVisible();
  await step(() => { listenerOf({ authorizedRounds: { benchmarkId } })(undefined, "complete"); listenerOf({ customRounds: { benchmarkId } })(grant(0.5), "complete"); });
  expect(screen.getByText(/0\.500 ★ best/)).toBeVisible();
  expect(get).not.toHaveBeenCalled();
});

it("asks the server once the audience read stays silent past the deadline", { timeout: 1000 }, /** A withdrawal cannot wait without end. */ async () => {
  const { get } = await open();
  await deliver(grant(0.75));
  await deliver(undefined);
  await step(undefined, ZERO_WAIT_DEADLINE_MS);
  expect(get).toHaveBeenCalledTimes(1);
});

it("reads an audience answer afresh after a reconnect and for another account", { timeout: 1000 }, /** One account's page never answers for the next. */ async () => {
  const { get, answer, select } = await open();
  await deliver(undefined);
  await deliverAuthorized(audienceGrant(0.5));
  const previous = listenerOf({ authorizedRounds: { benchmarkId } });
  await step(() => connectTo("disconnected"));
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  await answer(0);
  await step(() => connectTo("connected"));
  await step(() => previous(audienceGrant(0.875), "complete"));
  expect(screen.queryByRole("table")).toBeNull();
  await deliver(undefined);
  await deliverAuthorized(audienceGrant(0.625));
  expect(screen.getByText(/0\.625 ★ best/)).toBeVisible();
  const alices = audienceGrant(0.625);
  sync.userId = "bob";
  await step(() => select(benchmarkId));
  expect(screen.getByText("loading…")).toBeVisible();
  await deliver(undefined);
  await deliverAuthorized(alices);
  expect(screen.queryByRole("table")).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
});

it.each([["signed-in", deliver, grant], ["audience", deliverAuthorized, audienceGrant]] as const)("drops an earlier REST page when a cached %s answer turns out withdrawn", { timeout: 1000 }, /** The cached row was never shown, so only its withdrawal says the page is old. */ async (_, send, row) => {
  const { get, answer } = await open();
  await deliver(undefined);
  await deliverAuthorized(undefined);
  await answer(0);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
  await send(row(0.5), "cached");
  await send(undefined);
  expect(screen.queryByText(/No scored runs yet/)).toBeNull();
  expect(get).toHaveBeenCalledTimes(2);
  await answer(1);
  expect(screen.getByText(/No scored runs yet/)).toBeVisible();
});
