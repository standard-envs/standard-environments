// The member list's first page restarts its 3 s wait once (STA-873). Times are virtual ms from the mount, on fake timers;
// the hooks are the real ones over the fake replica, and REST pages wait until a step answers them.
import { QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { useCustomBenchmarkMembers } from "@/data/custom-benchmark-members-hooks";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { createQueryClient } from "@/lib/query-client";
import { ZeroReadProvider } from "@/lib/zero-reads";

import type { ZeroCustomMember } from "./zero-custom-members";
import { connectTo, resetSync, sync, syncJwt } from "./zero-reads.test-support";

vi.mock("@/lib/identity", /** The fake viewer. */ async () => (await import("./zero-reads.test-support")).identityModule);
vi.mock("../../../services/zero/src/schema", /** The fake schema. */ async () => (await import("./zero-reads.test-support")).schemaModule);
vi.mock("../../../services/zero/src/queries", /** Queries that name their arguments. */ async () => (await import("./zero-reads.test-support")).queriesModule);
vi.mock("@rocicorp/zero", /** The fake replica. */ async () => (await import("./zero-reads.test-support")).zeroModule);

/** The member-list reader's latest answer as a label: pending, rest, partial:N, whole:N or revoked. */
const reader = vi.hoisted(/** Start with no answer. */ () => ({ label: "none" }));
vi.mock("@/lib/zero-reads", /** The real module, with the member-list reader's answers labelled. */ async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/zero-reads")>();
  const { ZERO_PENDING } = await import("./zero-connection");
  return {
    ...actual,
    /** Answer as the real reader does and keep the answer's label. */
    useZeroCustomMemberList: (...args: Parameters<typeof actual.useZeroCustomMemberList>) => {
      const answer = actual.useZeroCustomMemberList(...args);
      reader.label = answer === undefined ? "rest" : answer === ZERO_PENDING ? "pending" : "items" in answer ? `${answer.partial ? "partial" : "whole"}:${answer.items.length}` : "revoked";
      return answer;
    },
  };
});

const A = "11111111-1111-4111-8111-111111111111";
const B = "22222222-2222-4222-8222-222222222222";
const DEV_USER = "alice";

/** The task id at *ordinal*. */
const taskIdOf = (ordinal: number) => `00000000-0000-4000-8000-${String(ordinal).padStart(12, "0")}`;
/** One member row of *benchmarkId* as the replica's member query returns it. */
const member = (benchmarkId: string, ordinal: number) => ({
  benchmarkId, ordinal, taskId: taskIdOf(ordinal), taskDigest: `sha256:t${ordinal}`, contributorId: "alice", org: "acme",
  name: `t${ordinal}`, title: `Task ${ordinal}`, domain: null, category: null, difficulty: null, tags: [], appSlugs: [],
  primaryDomainKey: null, primaryCapabilityKey: null, visibility: "private", provenance: "human", state: "accepted", version: 1,
  digest: `sha256:t${ordinal}`, forkedFromDigest: null, signedInRunCount: 0, signedInGradedTrialCount: 0,
  runReadiness: { runnable: true, admission: "accepted", reason: null }, runKeys: [{ key: "user:alice" }], viewerCounts: [],
  forkFacts: null, createdAt: Date.parse("2026-12-01T00:00:00Z"),
}) as unknown as ZeroCustomMember;
/** Members *from* through *to* of *benchmarkId*. */
const rows = (benchmarkId: string, from: number, to: number) => Array.from({ length: to - from + 1 }, /** The member at this place. */ (_, index) => member(benchmarkId, from + index));
/** The task ids of a whole *total*-member list in ordinal order. */
const taskIds = (total: number) => Array.from({ length: total }, /** The id at this ordinal. */ (_, ordinal) => taskIdOf(ordinal));
/** Where window *index* starts: the first window after nothing, each later one 200 rows on. */
const afterOf = (index: number) => (index === 0 ? undefined : 99 + 200 * (index - 1));
/** Window *index* of a *total*-member list, with the server's one-row lookahead. */
const windowRows = (benchmarkId: string, total: number, index: number) => index === 0
  ? rows(benchmarkId, 0, Math.min(100, total - 1))
  : rows(benchmarkId, 100 + 200 * (index - 1), Math.min(100 + 200 * index, total - 1));
/** One REST member as `fetchCustomBenchmarkMembers` returns it. */
const restMember = (ordinal: number) => ({
  ordinal, runCount: 0, gradedTrialCount: 0, canRun: true,
  task: { id: taskIdOf(ordinal), org: "acme", name: `t${ordinal}`, title: `Task ${ordinal}`, domain: null, category: null, difficulty: null, state: "accepted", version: 1, digest: `sha256:t${ordinal}` },
}) as unknown as customBenchmarksApi.CustomBenchmarkMember;
/** What a finished schedule leaves: no timer, every opened window released, one token fetch and no other fetch. */
const finished = (windows: number, aborts: string[] = []) => ({ timers: 0, aborts, windows, destroyed: windows, unsubscribed: windows, tokenFetches: 1, otherFetches: 0 });

/** The newest listener for *benchmarkId*'s window after *after* (undefined: its first window). */
function newestView(benchmarkId: string, after: number | undefined) {
  expect(sync.listeners, "every opened window has one listener").toHaveLength(sync.queries.length);
  const wanted = JSON.stringify({ customMembers: after === undefined ? { benchmarkId, limit: 100, forkFacts: false } : { benchmarkId, after, limit: 200, forkFacts: false } });
  for (let index = sync.queries.length - 1; index >= 0; index -= 1) if (JSON.stringify(sync.queries[index]) === wanted) return sync.listeners[index];
  throw new Error(`no window opened for ${wanted}`);
}

type Props = { benchmarkId: string; enabled: boolean };

/** Mount the real member hooks under their own page *view*, so its slow report is counted alone, and return a schedule's controls. */
async function start(view: string, initial: Props) {
  reader.label = "none";
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
  const t0 = Date.now();
  /** Virtual ms since the mount. */
  const now = () => Date.now() - t0;
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  const fetched: string[] = [];
  /** Whether *url* is the replica token's. */
  const isToken = (url: string) => url.endsWith("/sync/token");
  vi.stubGlobal("fetch", vi.fn(/** Answer the replica token and refuse anything else. */ async (input: unknown) => {
    fetched.push(String(input));
    if (isToken(String(input))) return Response.json({ token: syncJwt("sync-jwt") });
    throw new TypeError(`unplanned fetch: ${String(input)}`);
  }));
  window.history.pushState({}, "", `/benchmarks/custom/${initial.benchmarkId}?view=${view}`);
  const restPages = { starts: [] as string[], aborts: [] as string[], waiting: [] as { offset: number; limit: number; resolve: (page: customBenchmarksApi.CustomBenchmarkMemberPage) => void }[] };
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockImplementation(/** Hold each REST page until a step answers it. */ (_id, asked, signal) => {
    const offset = asked?.offset ?? 0;
    const limit = asked?.limit ?? 500; // the client's default page size, which the API's SELECT also caps
    restPages.starts.push(`offset${offset}@${now()}`);
    return new Promise((resolve, reject) => {
      restPages.waiting.push({ offset, limit, resolve });
      signal?.addEventListener("abort", /** Record the abort and end the page. */ () => { restPages.aborts.push(`offset${offset}@${now()}`); reject(signal.reason); });
    });
  });
  let wake = () => {};
  const push = sync.listeners.push.bind(sync.listeners);
  vi.spyOn(sync.listeners, "push").mockImplementation(/** Keep the listener and wake a step waiting for a window. */ (...listeners) => { const length = push(...listeners); wake(); return length; });
  /** A promise for the next window the read opens. */
  const nextWindow = () => new Promise<void>(/** Wake on the next window. */ (resolve) => { wake = resolve; });
  /** Let replica emissions, effects and queries settle without moving the clock. */
  const flush = async () => { for (let round = 0; round < 2; round += 1) await act(/** Run what is due now. */ async () => { await vi.advanceTimersByTimeAsync(0); }); };
  /** Wait outside act for *opened*, a window the token fetch or an effect opens, then let it settle. */
  const awaitWindow = async (opened: Promise<void>) => {
    const env = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean };
    const previous = env.IS_REACT_ACT_ENVIRONMENT;
    env.IS_REACT_ACT_ENVIRONMENT = false;
    try { await opened; } finally { env.IS_REACT_ACT_ENVIRONMENT = previous; }
    await flush();
  };
  const client = createQueryClient();
  const hook: { value?: ReturnType<typeof useCustomBenchmarkMembers> } = {};
  /** Mount the real consumer and keep its latest answer. */
  function Probe({ benchmarkId, enabled }: Props) { hook.value = useCustomBenchmarkMembers(DEV_USER, benchmarkId, enabled); return null; }
  /** The page under test for *props*. */
  const tree = (props: Props) => <QueryClientProvider client={client}><ZeroReadProvider><Probe {...props} /></ZeroReadProvider></QueryClientProvider>;
  /** Slow fallbacks of the member list reported for this page view. */
  const slow = () => vi.mocked(navigator.sendBeacon).mock.calls.filter(/** A slow member-list report from this view. */ ([, body]) => {
    const report = JSON.parse(String(body)) as { kind?: string; read?: string; reason?: string; view?: string };
    return report.kind === "fallback" && report.read === "customBenchmarks.members" && report.reason === "slow" && report.view === view;
  }).length;
  const firstWindow = nextWindow();
  const page = render(tree(initial));
  if (initial.enabled) {
    await awaitWindow(firstWindow);
    expect(now(), "the first window opens at the mount instant").toBe(0);
  } else await flush();
  return {
    /** Move the clock to virtual *at* ms and let everything then due run. */
    async to(at: number) {
      expect(at, "a schedule runs forward").toBeGreaterThanOrEqual(now());
      await act(/** Let the clock run to *at*. */ async () => { await vi.advanceTimersByTimeAsync(at - now()); });
      await flush();
    },
    /** Deliver window *index* of a *total*-member list of *benchmarkId*, or *delivered* in its place. */
    async window(benchmarkId: string, total: number, index: number, delivered = windowRows(benchmarkId, total, index)) {
      const listener = newestView(benchmarkId, afterOf(index));
      await act(/** The replica answers the window. */ async () => { listener(delivered, "complete"); });
      await flush();
    },
    /** The replica reports *benchmarkId*'s first window as not yet known. */
    async unknown(benchmarkId: string) {
      const listener = newestView(benchmarkId, undefined);
      await act(/** The replica answers unknown. */ async () => { listener([], "unknown"); });
      await flush();
    },
    /** Answer the waiting REST page at *offset* of a *total*-member list with its next *count* members, never more than the page asked for. */
    async resolveRest(total: number, offset = 0, count = total - offset) {
      const index = restPages.waiting.findIndex(/** The REST page at this offset. */ (entry) => entry.offset === offset);
      expect(index, `REST page at offset ${offset} is waiting`).toBeGreaterThanOrEqual(0);
      const [waiting] = restPages.waiting.splice(index, 1);
      expect(count, `REST page at offset ${offset} holds at most its limit`).toBeLessThanOrEqual(waiting.limit);
      const items = Array.from({ length: count }, /** The REST member at this place. */ (_, place) => restMember(offset + place));
      await act(/** REST answers. */ async () => { waiting.resolve({ items, total, limit: waiting.limit, offset }); });
      await flush();
    },
    /** Re-render with *props*, waiting for the window an enabled read opens. */
    async rerender(props: Props) {
      const opened = nextWindow();
      await act(/** Render the new props. */ async () => { page.rerender(tree(props)); });
      if (props.enabled) await awaitWindow(opened);
    },
    /** Lose the replica's connection. */
    async disconnect() {
      await act(/** The replica goes offline. */ async () => { connectTo("disconnected", "offline"); });
      await flush();
    },
    /** Connect a new epoch and wait for its first window. */
    async reconnect() {
      const opened = nextWindow();
      await act(/** The replica connects again. */ async () => { connectTo("connected"); });
      await awaitWindow(opened);
    },
    /** What the page has now: the reader's answer, the rows shown and their source, REST pages started and slow reports. */
    state: () => ({ list: reader.label, rows: hook.value?.data?.length ?? null, fromZero: hook.value?.fromZero, waiting: hook.value?.restFallbackPending, rest: [...restPages.starts], slow: slow() }),
    /** The shown rows' task ids in order. */
    ids: () => hook.value?.data?.map(/** The row's task id. */ (row) => row.task.id),
    /** Unmount, clear the query client and report what is left: timers, aborted REST pages, windows and fetches. */
    async finish() {
      await act(/** Leave the page. */ async () => { page.unmount(); });
      await flush();
      client.clear();
      return {
        timers: vi.getTimerCount(), aborts: [...restPages.aborts],
        windows: sync.queries.length, destroyed: sync.destroy.mock.calls.length, unsubscribed: sync.unsubscribe.mock.calls.length,
        tokenFetches: fetched.filter(isToken).length, otherFetches: fetched.filter(/** Not the token. */ (url) => !isToken(url)).length,
      };
    },
  };
}

afterEach(/** Restore real timers and the sync fake. */ () => { vi.useRealTimers(); resetSync(); });

it("gives the rest of a first page 3 s from the page's arrival (direct open)", /** First page at 1 800, the rest at 3 840: no REST and no lost rows. */ async () => {
  const run = await start("t1-direct", { benchmarkId: A, enabled: true });
  await run.to(1800);
  await run.window(A, 601, 0);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100, fromZero: true, waiting: true });
  for (const at of [2999, 3000, 3839]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:100", rows: 100, rest: [] });
  }
  await run.to(3840);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, waiting: false, rest: [], slow: 0 });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(4));
});

it("gives an early first page its own 3 s (in-app open)", /** First page at 989, the rest at 3 644, inside the 3 989 deadline. */ async () => {
  const run = await start("t2b-in-app", { benchmarkId: A, enabled: true });
  await run.to(989);
  await run.window(A, 601, 0);
  for (const at of [2999, 3000, 3643]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:100", rows: 100, rest: [] });
  }
  await run.to(3644);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  await run.to(3989);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: [], slow: 0 });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(4));
});

it("restarts the wait at the first page only, not at a second partial", /** First page 2 200, 300 rows at 2 700, whole at 5 100, before 5 200. */ async () => {
  const run = await start("t2-two-partials", { benchmarkId: A, enabled: true });
  await run.to(2200);
  await run.window(A, 601, 0);
  await run.to(2700);
  await run.window(A, 601, 1);
  for (const at of [3000, 5099]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:300", rows: 300, rest: [] });
  }
  await run.to(5100);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  await run.to(5200);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: [], slow: 0 });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(4));
});

it("does not move the restarted wait for later, repeated or shrunk windows", /** 1 601 tasks: windows at 200, 1 000 and 2 000, window 0 again and shrunk at 2 500, the last never. */ async () => {
  const run = await start("t3-later-windows", { benchmarkId: A, enabled: true });
  await run.to(200);
  await run.window(A, 1601, 0);
  await run.to(1000);
  await run.window(A, 1601, 1);
  await run.to(2000);
  await run.window(A, 1601, 2);
  expect(run.state()).toMatchObject({ list: "partial:500" });
  await run.to(2500);
  await run.window(A, 1601, 0);
  expect(run.state()).toMatchObject({ list: "partial:500" });
  await run.window(A, 1601, 0, [...rows(A, 0, 49), ...rows(A, 51, 101)]);
  await run.to(3199);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100, rest: [], slow: 0 });
  await run.to(3200);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3200"], slow: 1 });
  await run.to(5000);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3200"], slow: 1 });
  expect(await run.finish()).toEqual(finished(5, ["offset0@5000"]));
});

it("falls back to REST 3 s after a first page when the rest stalls, reported once as slow", /** First page at 1 800 and nothing more. */ async () => {
  const run = await start("t4-stall", { benchmarkId: A, enabled: true });
  await run.to(1800);
  await run.window(A, 601, 0);
  await run.to(4799);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100, rest: [], slow: 0 });
  await run.to(4800);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@4800"], slow: 1 });
  expect(await run.finish()).toEqual(finished(2, ["offset0@4800"]));
});

it("waits under 3 s more for a first page that comes just before the deadline", /** First page at 2 999, then a stall: REST at 5 999. */ async () => {
  const run = await start("t5-bound", { benchmarkId: A, enabled: true });
  await run.to(2999);
  await run.window(A, 601, 0);
  await run.to(5998);
  expect(run.state()).toMatchObject({ list: "partial:100", rest: [], slow: 0 });
  await run.to(5999);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@5999"], slow: 1 });
  expect(await run.finish()).toEqual(finished(2, ["offset0@5999"]));
});

it("keeps REST's late rows until the whole Zero list replaces them", /** First page at 200, REST from 3 200 answers 500 rows at 3 300 and 101 at 3 400, the rest of Zero at 4 000. */ async () => {
  const run = await start("t6-late-rest-zero", { benchmarkId: A, enabled: true });
  await run.to(200);
  await run.window(A, 601, 0);
  await run.to(3199);
  expect(run.state()).toMatchObject({ list: "partial:100", rest: [] });
  await run.to(3200);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3200"] });
  await run.to(3300);
  await run.resolveRest(601, 0, 500);
  expect(run.state()).toMatchObject({ list: "rest", rows: null, rest: ["offset0@3200", "offset500@3300"] });
  await run.to(3400);
  await run.resolveRest(601, 500, 101);
  expect(run.state()).toMatchObject({ list: "rest", rows: 601, fromZero: false, waiting: false, rest: ["offset0@3200", "offset500@3300"] });
  expect(run.ids()).toEqual(taskIds(601));
  await run.to(4000);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, waiting: false, rest: ["offset0@3200", "offset500@3300"] });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(4));
});

it("still falls back at 3 s when no first page comes", /** No window ever answers. */ async () => {
  const run = await start("t7-never-first", { benchmarkId: A, enabled: true });
  await run.to(2999);
  expect(run.state()).toMatchObject({ list: "pending", rest: [] });
  await run.to(3000);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3000"], slow: 1 });
  expect(await run.finish()).toEqual(finished(1, ["offset0@3000"]));
});

it("never revives a wait that already went to REST", /** No page by 3 000, a first page at 3 500, the rest at 4 000. */ async () => {
  const run = await start("t8-late-first", { benchmarkId: A, enabled: true });
  await run.to(3000);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3000"] });
  await run.to(3500);
  await run.window(A, 601, 0);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3000"] });
  await run.to(4000);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: ["offset0@3000"] });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(4, ["offset0@4000"]));
});

it("takes REST at once for a first page with incomplete viewer facts", /** One row of the first page at 1 800 has no run keys. */ async () => {
  const run = await start("t9-incomplete-facts", { benchmarkId: A, enabled: true });
  await run.to(1800);
  const incomplete = windowRows(A, 601, 0).map(/** Drop row 5's run keys. */ (row) => (row.ordinal === 5 ? { ...row, runKeys: undefined } as unknown as ZeroCustomMember : row));
  await run.window(A, 601, 0, incomplete);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: null, fromZero: false, rest: ["offset0@1800"] });
  expect(await run.finish()).toEqual(finished(2, ["offset0@1800"]));
});

it("keeps today's clock for a same-key reconnect after the whole list", /** Whole at 1 000, offline at 1 500, a new epoch at 1 600, its first page at 1 800, then a stall. */ async () => {
  const run = await start("t10-reconnect", { benchmarkId: A, enabled: true });
  await run.to(1000);
  for (const index of [0, 1, 2, 3]) await run.window(A, 601, index);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true });
  await run.to(1500);
  await run.disconnect();
  expect(run.state()).toMatchObject({ list: "rest", rows: 601, rest: ["offset0@1500"] });
  await run.to(1600);
  await run.reconnect();
  expect(run.state()).toMatchObject({ list: "rest", rows: 601 });
  await run.to(1800);
  await run.window(A, 601, 0);
  await run.to(4799);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 601, rest: ["offset0@1500"], slow: 0 });
  await run.to(4800);
  expect(run.state()).toMatchObject({ list: "rest", rows: 601, rest: ["offset0@1500"], slow: 1 });
  expect(await run.finish()).toEqual(finished(6, ["offset0@4800"]));
});

it("gives a newly opened benchmark its own first-page restart", /** A at the mount, B at 500, B's first page at 700 and its rest at 3 600. */ async () => {
  const run = await start("t11-switch-complete", { benchmarkId: A, enabled: true });
  await run.to(500);
  await run.rerender({ benchmarkId: B, enabled: true });
  await run.to(700);
  await run.window(B, 601, 0);
  for (const at of [3500, 3599]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:100", rows: 100, rest: [] });
  }
  await run.to(3600);
  await run.window(B, 601, 1);
  await run.window(B, 601, 2);
  await run.window(B, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: [], slow: 0 });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(5));
});

it("falls back 3 s after a newly opened benchmark's first page when its rest stalls", /** A at the mount, B at 500, B's first page at 700 and nothing more. */ async () => {
  const run = await start("t11-switch-stall", { benchmarkId: A, enabled: true });
  await run.to(500);
  await run.rerender({ benchmarkId: B, enabled: true });
  await run.to(700);
  await run.window(B, 601, 0);
  await run.to(3699);
  expect(run.state()).toMatchObject({ list: "partial:100", rest: [], slow: 0 });
  await run.to(3700);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3700"], slow: 1 });
  expect(await run.finish()).toEqual(finished(3, ["offset0@3700"]));
});

it("counts a disabled read's wait from when it is enabled", /** Disabled at the mount, enabled at 1 000, first page at 2 800, the rest at 4 500. */ async () => {
  const run = await start("t12-enable", { benchmarkId: A, enabled: false });
  await run.to(1000);
  await run.rerender({ benchmarkId: A, enabled: true });
  await run.to(2800);
  await run.window(A, 601, 0);
  for (const at of [4000, 4499]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:100", rows: 100, rest: [] });
  }
  await run.to(4500);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: [], slow: 0 });
  expect(await run.finish()).toEqual(finished(4));
});

it("starts a benchmark's return fresh after its deadline and another benchmark's silent wait", /** A times out at 3 000, B waits from 3 500, A waits again from 4 500: first page 6 300, rest 8 340. */ async () => {
  const run = await start("t14-return-after-timeout", { benchmarkId: A, enabled: true });
  await run.to(3000);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3000"], slow: 1 });
  await run.to(3500);
  await run.rerender({ benchmarkId: B, enabled: true });
  expect(run.state()).toMatchObject({ list: "pending" });
  await run.to(4500);
  await run.rerender({ benchmarkId: A, enabled: true });
  expect(run.state()).toMatchObject({ list: "pending" });
  await run.to(6300);
  await run.window(A, 601, 0);
  for (const at of [7499, 7500, 8339]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:100", rows: 100, rest: ["offset0@3000"] });
  }
  await run.to(8340);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: ["offset0@3000"] });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(6, ["offset0@3500"]));
});

it("restarts a returning benchmark's wait at its fresh first page, so its remaining pages arrive before REST", /** A's first page at 200, B silent from 1 000, A again at 2 000 waits for its fresh first page at 3 800, which restarts its wait to 6 800; remaining pages at 5 840 finish without REST. */ async () => {
  const run = await start("t14b-return-shown", { benchmarkId: A, enabled: true });
  await run.to(200);
  await run.window(A, 601, 0);
  await run.to(1000);
  await run.rerender({ benchmarkId: B, enabled: true });
  expect(run.state()).toMatchObject({ list: "pending" });
  await run.to(2000);
  await run.rerender({ benchmarkId: A, enabled: true });
  expect(run.state()).toMatchObject({ list: "pending", rows: null });
  await run.to(3800);
  await run.window(A, 601, 0);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100 });
  await run.to(5000);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100, rest: [], slow: 0 });
  await run.to(5840);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: [], slow: 0 });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(7));
});

it("starts a benchmark's return fresh after its whole first visit and another benchmark's unknown answer", /** A whole at 200 with 50 tasks, B unknown at 1 500, A waits again from 2 000 with 601: first page 3 800, rest 5 840. */ async () => {
  const run = await start("t14c-return-after-whole", { benchmarkId: A, enabled: true });
  await run.to(200);
  await run.window(A, 50, 0);
  expect(run.state()).toMatchObject({ list: "whole:50", rows: 50 });
  await run.to(1000);
  await run.rerender({ benchmarkId: B, enabled: true });
  await run.to(1500);
  await run.unknown(B);
  expect(run.state()).toMatchObject({ list: "pending" });
  await run.to(2000);
  await run.rerender({ benchmarkId: A, enabled: true });
  expect(run.state()).toMatchObject({ list: "pending" });
  await run.to(3800);
  await run.window(A, 601, 0);
  for (const at of [4999, 5000, 5839]) {
    await run.to(at);
    expect(run.state(), `at ${at}`).toMatchObject({ list: "partial:100", rows: 100, rest: [] });
  }
  await run.to(5840);
  await run.window(A, 601, 1);
  await run.window(A, 601, 2);
  await run.window(A, 601, 3);
  expect(run.state()).toMatchObject({ list: "whole:601", rows: 601, fromZero: true, rest: [], slow: 0 });
  expect(run.ids()).toEqual(taskIds(601));
  expect(await run.finish()).toEqual(finished(6));
});

it("keeps the enable's clock when Tasks reopens after a timed-out first wait", /** Deadline at 3 000, hidden at 3 500, shown at 4 500, first page at 6 500 and no rest: REST at 7 500, not 9 500. */ async () => {
  const run = await start("t15-timeout-toggle", { benchmarkId: A, enabled: true });
  await run.to(2999);
  expect(run.state()).toMatchObject({ list: "pending", rest: [] });
  await run.to(3000);
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3000"], slow: 1 });
  await run.to(3500);
  await run.rerender({ benchmarkId: A, enabled: false });
  expect(run.state()).toMatchObject({ list: "rest", rest: ["offset0@3000"] });
  await run.to(4500);
  await run.rerender({ benchmarkId: A, enabled: true });
  expect(run.state()).toMatchObject({ list: "pending", rows: null, rest: ["offset0@3000"] });
  await run.to(6500);
  await run.window(A, 601, 0);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100, fromZero: true, waiting: true });
  await run.to(7499);
  expect(run.state()).toMatchObject({ list: "partial:100", rows: 100, rest: ["offset0@3000"], slow: 1 });
  await run.to(7500);
  expect(run.state()).toMatchObject({ list: "rest", rows: null, rest: ["offset0@3000"], slow: 1 });
  await run.to(8000);
  expect(run.state()).toMatchObject({ list: "rest", rows: null, rest: ["offset0@3000"], slow: 1 });
  expect(await run.finish()).toEqual(finished(3, ["offset0@8000"]));
});
