import { afterEach, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  fetchRefinementList,
  fetchWorkflowRefinement,
  recordsOf,
  resolvedTrackerOf,
  withoutStarts,
  type WorkflowRecords,
} from "./refinement-client";

const WF = "f0000000-0000-4000-8000-000000000001";
const OTHER = "f0000000-0000-4000-8000-000000000002";
const PR = "https://github.com/example/shop/pull/12";

/** A fixed ISO timestamp on December *day*. */
function at(day: number): string {
  return `2026-12-${String(day).padStart(2, "0")}T00:00:00+00:00`;
}

/** An action offered by the service. */
function action(id: string, label: string) {
  return { id, label, enabled: true, why_not: null, input: [] };
}

/** A workflow record matching the service format. */
function workflow(over: Record<string, unknown> = {}) {
  return {
    id: WF,
    name: "Shop",
    status: "idle",
    own: true,
    problem: null,
    lanes: 1,
    lanes_on: 1,
    runs: 1,
    open: 0,
    master_due: false,
    hide_off: false,
    group: null,
    actions: [],
    ...over,
  };
}

/** A lane record matching the service format. */
function lane(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF,
    name,
    on: true,
    grouping: "off",
    status: "done",
    runs: 1,
    open: 0,
    next_run: null,
    latest: null,
    actions: [],
    ...over,
  };
}

/** A run record matching the service format. */
function run(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF,
    lane: "web",
    name,
    started_at: at(1),
    saved_at: at(2),
    finished: true,
    trace_files: 3,
    refined: true,
    refined_by: "loop",
    refined_at: at(3),
    importing_since: null,
    waiting: null,
    outcomes: null,
    board: null,
    rounds: [],
    round: null,
    actions: [],
    ...over,
  };
}

/** A round record matching the service format. */
function round(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    kind: "lane",
    workflow: WF,
    lane: "web",
    run: "monday",
    created_at: at(2),
    status: "plan_ready",
    grouped: false,
    retry_of: null,
    group: null,
    sources: [],
    agent: { cli: "claude", model: "claude-opus-5-5", effort: "high", own_login: false },
    stages: [{ label: "plan", position: 1, status: "done", started_at: at(2), ended_at: at(2) }],
    failure: null,
    actions: [],
    ...over,
  };
}

/** A tracker row matching the service format. */
function trackerRow(roundId: string, over: Record<string, unknown> = {}) {
  return {
    round: roundId,
    role: "newest",
    phase: "plan",
    at: at(5),
    queued_at: null,
    pr_url: null,
    ...over,
  };
}

/** Stub global fetch to answer with JSON and record every requested URL. */
function mockFetch(status: number, body: unknown) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      calls.push(String(input));
      return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("preserves tracker order, missing times, full history and exact lane+folder saved_at in one fetch", async () => {
  const payload = {
    format: 1,
    workflows: [
      workflow({
        group: {
          number: 3,
          done: [],
          review: [],
          waiting: [],
          failed: [],
          missing: ["web"],
          asked: false,
          waits_for_button: false,
          picked: [],
          note: null,
          last: { number: 2, round: "run-10", note: null },
        },
        actions: [action("master_now", "Plan the master now"), action("replan", "Plan the master again")],
      }),
    ],
    lanes: [lane("web", { grouping: "on" }), lane("ios", { grouping: "off" })],
    runs: [
      // Newer run in the same lane appears first; another lane shares folder "monday".
      run("tuesday", { lane: "web", saved_at: at(12), round: null, rounds: [] }),
      run("monday", { lane: "ios", saved_at: at(4), round: null, rounds: [] }),
      run("monday", { lane: "web", saved_at: at(1), round: "run-8", rounds: ["run-4", "run-6", "run-8"] }),
    ],
    rounds: [
      round("run-4", { status: "plan_failed", created_at: at(2) }),
      round("run-5", { kind: "custom", status: "plan_ready", created_at: at(3) }),
      round("run-6", { status: "plan_in_master", created_at: at(6) }),
      round("run-7", {
        kind: "master",
        lane: null,
        run: null,
        group: 1,
        sources: [{ lane: "web", run: "monday", round: "run-6" }],
        status: "building",
        created_at: at(7),
        actions: [action("retry_build", "Retry the build")],
      }),
      round("run-8", {
        status: "plan_failed",
        run_name: "Monday run",
        retry_of: "run-4",
        failure: { code: "planner_gave_up", summary: "The planner stopped without a plan." },
        created_at: at(8),
      }),
      round("run-10", {
        kind: "master",
        lane: null,
        run: null,
        group: 2,
        sources: [{ lane: "web", run: "monday", run_name: "Monday run", round: "run-6" }],
        status: "plan_queued",
        created_at: at(10),
      }),
    ],
    tracker: [
      trackerRow("run-6", { role: "earlier", phase: "plan", at: null, queued_at: null, pr_url: null }),
      trackerRow("run-10", { role: "master", phase: "plan", at: at(10), queued_at: at(10), pr_url: null }),
      trackerRow("run-8", { role: "newest", phase: "plan", at: at(9), queued_at: null, pr_url: null }),
      trackerRow("run-7", { role: "earlier", phase: "build", at: at(9), queued_at: at(7), pr_url: null }),
    ],
  };

  const calls = mockFetch(200, payload);
  const doc = await fetchWorkflowRefinement(WF);
  const records = recordsOf([doc], WF);
  const resolved = resolvedTrackerOf(records);

  expect(calls).toHaveLength(1);
  expect(calls[0]).toContain(`/refinement/workflows/${WF}`);
  expect(records.rounds?.map((r) => r.id)).toEqual(["run-4", "run-5", "run-6", "run-7", "run-8", "run-10"]);
  expect(records.runs?.map((r) => [r.lane, r.folder, r.savedAt])).toEqual([
    ["web", "tuesday", at(12)],
    ["ios", "monday", at(4)],
    ["web", "monday", at(1)],
  ]);
  expect(records.tracker).toEqual([
    { round: "run-6", role: "earlier", phase: "plan", at: null, queuedAt: null, prUrl: null },
    { round: "run-10", role: "master", phase: "plan", at: at(10), queuedAt: at(10), prUrl: null },
    { round: "run-8", role: "newest", phase: "plan", at: at(9), queuedAt: null, prUrl: null },
    { round: "run-7", role: "earlier", phase: "build", at: at(9), queuedAt: at(7), prUrl: null },
  ]);
  expect(resolved?.map((row) => [row.entry.round, row.entry.role, row.round.kind, row.round.group, row.run?.folder ?? null, row.runSavedAt])).toEqual([
    ["run-6", "earlier", "lane", null, "monday", at(1)],
    ["run-10", "master", "master", 2, null, null],
    ["run-8", "newest", "lane", null, "monday", at(1)],
    ["run-7", "earlier", "master", 1, null, null],
  ]);
  expect(resolved?.[2]?.round.runName).toBe("Monday run");
  expect(resolved?.[2]?.round.retryOf).toBe("run-4");
  expect(resolved?.[2]?.round.failure?.code).toBe("planner_gave_up");
  expect(resolved?.[1]?.round.sources).toEqual([{ lane: "web", run: "monday", runName: "Monday run", round: "run-6" }]);
});

it("distinguishes absent tracker (list, legacy detail, unseen) from explicit empty tracker", async () => {
  const listCalls = mockFetch(200, [{ format: 1, workflows: [workflow()], lanes: [lane("web")] }]);
  const listed = await fetchRefinementList();
  const fromList = recordsOf(listed, WF);
  expect(listCalls).toHaveLength(1);
  expect(fromList.runs).toBeNull();
  expect(fromList.rounds).toBeNull();
  expect(fromList.tracker).toBeNull();
  expect(resolvedTrackerOf(fromList)).toBeNull();

  // Legacy detail omitting tracker and run.saved_at
  const legacyRun = run("monday");
  delete (legacyRun as Record<string, unknown>).saved_at;
  mockFetch(200, { format: 1, workflows: [workflow()], lanes: [lane("web")], runs: [legacyRun], rounds: [round("r1")] });
  const legacy = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(legacy.tracker).toBeNull();
  expect(resolvedTrackerOf(legacy)).toBeNull();
  expect(legacy.runs?.[0]?.savedAt).toBeNull();

  // Unseen workflow: four empty lists, tracker omitted
  mockFetch(200, { format: 1, workflows: [], lanes: [], runs: [], rounds: [] });
  const unseen = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(unseen.workflow).toBeNull();
  expect(unseen.tracker).toBeNull();
  expect(resolvedTrackerOf(unseen)).toBeNull();

  // Listed workflow with explicit empty tracker: never infer rows from rounds
  mockFetch(200, { format: 1, workflows: [workflow()], lanes: [lane("web")], runs: [run("monday")], rounds: [round("r1")], tracker: [] });
  const empty = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(empty.tracker).toEqual([]);
  expect(resolvedTrackerOf(empty)).toEqual([]);
  expect(empty.rounds?.map((r) => r.id)).toEqual(["r1"]);
});

it("handles no group, an off lane named master, and a masterless last group without confusion", async () => {
  mockFetch(200, {
    format: 1,
    workflows: [workflow({ group: null })],
    lanes: [lane("master", { on: false, grouping: "off", status: "off" })],
    runs: [run("monday", { lane: "master", saved_at: at(1), round: "new", rounds: ["old", "new"] })],
    rounds: [
      round("old", { lane: "master", run: "monday", status: "plan_ready" }),
      round("new", { lane: "master", run: "monday", status: "pr_opened" }),
      round("m1", { kind: "master", lane: null, run: null, group: 1, status: "plan_ready" }),
    ],
    tracker: [
      trackerRow("new", { role: "newest", phase: "build", at: at(6), queued_at: at(4), pr_url: PR }),
      trackerRow("old", { role: "earlier", phase: "plan", at: at(2), queued_at: null, pr_url: null }),
      trackerRow("m1", { role: "earlier", phase: "plan", at: at(1), queued_at: null, pr_url: null }),
    ],
  });
  const records = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  const resolved = resolvedTrackerOf(records);

  expect(records.workflow?.group).toBeNull();
  expect(resolved?.map((row) => [row.entry.round, row.round.kind, row.round.lane, row.run?.lane ?? null, row.runSavedAt, row.entry.prUrl])).toEqual([
    ["new", "lane", "master", "master", at(1), PR],
    ["old", "lane", "master", "master", at(1), null],
    ["m1", "master", null, null, null, null],
  ]);

  // Masterless last group preserves note and round: null while keeping earlier tracker rows
  mockFetch(200, {
    format: 1,
    workflows: [
      workflow({
        group: {
          number: 4,
          done: [],
          review: [],
          waiting: [],
          failed: [],
          missing: [],
          asked: false,
          waits_for_button: false,
          picked: [],
          note: null,
          last: { number: 3, round: null, note: { summary: "The planner gave up." } },
        },
      }),
    ],
    lanes: [lane("web")],
    runs: [run("monday")],
    rounds: [round("r1")],
    tracker: [trackerRow("r1", { role: "newest", phase: null, at: null, queued_at: null, pr_url: null })],
  });
  const masterless = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(masterless.workflow?.group?.last).toEqual({ number: 3, round: null, note: "The planner gave up." });
  expect(masterless.tracker).toEqual([{ round: "r1", role: "newest", phase: null, at: null, queuedAt: null, prUrl: null }]);
});

it("scopes tracker rows to the requested workflow and drops stale or cross-workflow references", async () => {
  mockFetch(200, {
    format: 1,
    workflows: [workflow({ id: WF }), workflow({ id: OTHER })],
    lanes: [lane("web", { workflow: WF }), lane("web", { workflow: OTHER })],
    runs: [run("monday", { workflow: WF, saved_at: at(2) }), run("monday", { workflow: OTHER, saved_at: at(9) })],
    rounds: [round("r-wf", { workflow: WF, run: "monday" }), round("r-other", { workflow: OTHER, run: "monday" })],
    tracker: [
      trackerRow("r-stale", { role: "newest", at: at(10) }),
      trackerRow("r-other", { role: "newest", at: at(9) }),
      trackerRow("r-wf", { role: "newest", at: at(5) }),
    ],
  });
  const doc = await fetchWorkflowRefinement(WF);
  const forWf = recordsOf([doc], WF);
  expect(forWf.tracker?.map((r) => r.round)).toEqual(["r-wf"]);
  expect(resolvedTrackerOf(forWf)?.map((r) => [r.entry.round, r.runSavedAt])).toEqual([["r-wf", at(2)]]);

  const forOther = recordsOf([doc], OTHER);
  expect(forOther.tracker?.map((r) => r.round)).toEqual(["r-other"]);
  expect(resolvedTrackerOf(forOther)?.map((r) => [r.entry.round, r.runSavedAt])).toEqual([["r-other", at(9)]]);

  const forMissing = recordsOf([doc], "f0000000-0000-4000-8000-000000000099");
  expect(forMissing.workflow).toBeNull();
  expect(forMissing.tracker).toBeNull();

  // Direct stale row on WorkflowRecords is also skipped cleanly by resolvedTrackerOf
  const withStale: WorkflowRecords = {
    ...forWf,
    tracker: [
      { round: "missing-id", role: "newest", phase: "plan", at: at(8), queuedAt: null, prUrl: null },
      ...(forWf.tracker ?? []),
    ],
  };
  expect(resolvedTrackerOf(withStale)?.map((r) => r.entry.round)).toEqual(["r-wf"]);

  // Stale list seed omitting runs/rounds keeps tracker null even if tracker is present
  const staleListDoc = { format: 1, workflows: [workflow()], lanes: [lane("web")], tracker: [trackerRow("r-wf")] };
  mockFetch(200, [staleListDoc]);
  const staleSeed = recordsOf(await fetchRefinementList(), WF);
  expect(staleSeed.tracker).toBeNull();
  expect(resolvedTrackerOf(staleSeed)).toBeNull();
});

it("preserves unknown optional fields and future enum values without rejecting the document", async () => {
  mockFetch(200, {
    format: 1,
    future_flag: true,
    workflows: [workflow({ future_wf: 1 })],
    lanes: [lane("web", { future_lane: "x" })],
    runs: [run("monday", { saved_at: at(3), future_run: [1, 2] })],
    rounds: [round("r1", { future_round: { a: 1 } })],
    tracker: [trackerRow("r1", { role: "pinned", phase: "verify", at: at(5), future_row: "keep-going" })],
  });
  const records = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(records.tracker).toEqual([{ round: "r1", role: "pinned", phase: "verify", at: at(5), queuedAt: null, prUrl: null }]);
  expect(resolvedTrackerOf(records)?.[0]?.entry.role).toBe("pinned");
  expect(resolvedTrackerOf(records)?.[0]?.entry.phase).toBe("verify");
});

it("preserves tracker and savedAt for shared read-only viewers and plugin-off withoutStarts", async () => {
  mockFetch(200, {
    format: 1,
    workflows: [
      workflow({
        actions: [action("master_now", "Plan the master now"), action("replan", "Plan the master again")],
      }),
    ],
    lanes: [
      lane("web", { on: true, actions: [action("switch", "On")] }),
      lane("off-lane", { on: false, actions: [action("switch", "On")] }),
    ],
    runs: [run("monday", { saved_at: at(2), actions: [action("refine", "Refine again"), action("mark_refined", "Refined")] })],
    rounds: [
      round("r1", {
        status: "build_failed",
        actions: [action("retry_build", "Retry build"), action("retry_pull_request", "Retry PR")],
      }),
    ],
    tracker: [trackerRow("r1", { role: "newest", phase: "build", at: at(6), queued_at: at(4), pr_url: null })],
  });
  const owner = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  const stripped = withoutStarts(owner);

  expect(stripped.workflow?.masterNow).toBeNull();
  expect(stripped.workflow?.replan).toBeNull();
  expect(stripped.lanes.find((l) => l.name === "web")?.switchAction).not.toBeNull();
  expect(stripped.lanes.find((l) => l.name === "off-lane")?.switchAction).toBeNull();
  expect(stripped.runs?.[0]?.refine).toBeNull();
  expect(stripped.runs?.[0]?.mark).not.toBeNull();
  expect(stripped.runs?.[0]?.savedAt).toBe(at(2));
  expect(stripped.tracker).toEqual(owner.tracker);

  // Resolved rows come from stripped.rounds and stripped.runs (no unredacted second copy)
  const resolved = resolvedTrackerOf(stripped);
  expect(resolved).toHaveLength(1);
  expect(resolved?.[0]?.round.retryBuild).toBeNull();
  expect(resolved?.[0]?.round.retryPullRequest).toBeNull();
  expect(resolved?.[0]?.run?.refine).toBeNull();
  expect(resolved?.[0]?.runSavedAt).toBe(at(2));

  // Shared read-only response has empty actions and keeps tracker + savedAt
  mockFetch(200, {
    format: 1,
    workflows: [workflow({ own: false, actions: [] })],
    lanes: [lane("web", { actions: [] })],
    runs: [run("monday", { saved_at: at(2), actions: [] })],
    rounds: [round("r1", { actions: [] })],
    tracker: [trackerRow("r1", { role: "newest", phase: "build", at: at(6), pr_url: PR })],
  });
  const shared = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(shared.workflow?.masterNow).toBeNull();
  expect(shared.tracker).toEqual([{ round: "r1", role: "newest", phase: "build", at: at(6), queuedAt: null, prUrl: PR }]);
  expect(resolvedTrackerOf(shared)?.[0]?.runSavedAt).toBe(at(2));

  // withoutStarts preserves empty [] and null tracker states distinctly
  expect(withoutStarts({ ...owner, tracker: [] }).tracker).toEqual([]);
  expect(withoutStarts({ ...owner, tracker: null }).tracker).toBeNull();
});

it("surfaces service unavailability and rejects malformed tracker rows", async () => {
  mockFetch(503, { detail: "Refinement is unavailable." });
  await expect(fetchWorkflowRefinement(WF)).rejects.toBeInstanceOf(DatasetRequestError);

  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [lane("web")],
    runs: [],
    rounds: [],
    tracker: [{ role: "newest", phase: "plan", at: null, queued_at: null, pr_url: null }],
  });
  await expect(fetchWorkflowRefinement(WF)).rejects.toThrow();
});
