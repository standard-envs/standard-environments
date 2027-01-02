import { afterEach, expect, it, vi } from "vitest";

import { DatasetRequestError } from "./dataset-client";
import {
  buildEvalFromMap,
  decideEvalTask,
  DECISIONS,
  deleteEvalArtifact,
  EvalArtifactConflictError,
  fetchEval,
  fetchEvalBuildForm,
  fetchEvalForm,
  fetchEvalArtifact,
  statePackOverviewOf,
  fetchEvalArtifactFile,
  fetchEvalArtifacts,
  fetchEvalLibrary,
  fetchEvalLibraryTask,
  evalArtifactPullCommand,
  isArtifactSection,
  fetchEvalMap,
  fetchEvalVariation,
  fetchEvals,
  fetchRefinementList,
  fetchRoundPlan,
  fetchTaskFile,
  fetchWorkflowRefinement,
  markRun,
  readRefinementLogs,
  recordsOf,
  refineRun,
  refinementKeys,
  resolvedTrackerOf,
  saveEddArtifact,
  saveEvalBuildArtifact,
  saveEvalPlanArtifact,
  savePlanComment,
  saveRefinementSetting,
  saveWorkflowDatabase,
  switchLane,
  withoutStarts,
  type AgentPick,
  type EvalArtifactSection,
  type PressedRun,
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

/** A lane override entry matching the service format. */
function laneOverride(name: string, label: string, value: unknown, over: Record<string, unknown> = {}) {
  return { name, label, value, ...over };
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

it("reads the API's extended format 1 logs and drops fields the drawer does not use", async () => {
  const at = "2026-12-30T19:40:00Z";
  const batch = { state: "RUNNING", timestamps: {}, created_at: at };
  mockFetch(200, {
    format: 1, display: "Logs",
    refinement_logs: {
      progress: [{ phase: "plan", text: "Queued", at, step: 1 }],
      activity: [], batch, finished: false,
    },
  });
  await expect(readRefinementLogs(WF, { round_id: "shop-web-1" })).resolves.toEqual({
    progress: [{ phase: "plan", text: "Queued", at }], activity: [], batch,
  });
});

it("rejects an unsupported logs format and a non-string Batch timestamp", async () => {
  const lines = { progress: [], activity: [] };
  const selector = { round_id: "shop-web-1" };
  mockFetch(200, { format: 2, refinement_logs: lines });
  await expect(readRefinementLogs(WF, selector)).rejects.toMatchObject({ name: "ZodError" });
  mockFetch(200, {
    format: 1, refinement_logs: { ...lines, batch: { state: "RUNNING", timestamps: { RUNNING: 123 } } },
  });
  await expect(readRefinementLogs(WF, selector)).rejects.toMatchObject({ name: "ZodError" });
});

/** A counted section of an approved plan. */
function section(count: number) {
  return { heading: "Changes", count };
}

/** The smallest eval form the service sends, with the given rubric. */
function evalForm(rubric: object) {
  return {
    format: 1,
    form: {
      source: { repository: null, commit: null }, folders: [], cut: false, rubric,
      fields: [], roles: [], runs: [], running: [], newer_round: null, refused: null,
      actions: [{ id: "start", input: [] }],
    },
  };
}

it("rejects a section count that is not a whole number", async () => {
  mockFetch(200, evalForm({ available: true, default: true, sections: [section(3)] }));
  await expect(fetchEvalForm(WF, "shop-web-1")).resolves.toMatchObject({ rubric: { sections: [section(3)] } });
  for (const count of [1.5, -1]) {
    mockFetch(200, evalForm({ available: true, default: true, sections: [section(count)] }));
    await expect(fetchEvalForm(WF, "shop-web-1")).rejects.toThrow();
  }
});

it("retains the service outlook while accepting old and missing maps", async () => {
  const map = {
    events: 2, files: { total: 1, cited: 1, left_out: [], uncovered: [] }, members: [],
    start: { repository: null, start_commit: null, final_commit: null, compared_commit: null, opening: null },
    gym: null, facts: [], open_questions: [], needs_git_history: false,
  };
  const outlook = {
    mapped: true, needs: [{ name: "Worker", support: "adapter_required" }],
    trial: { runs: false, minutes: 10, why_not: "unknown_runtime" },
  };
  mockFetch(200, { map: { ...map, outlook } });
  expect((await fetchEvalMap("eval-1"))?.outlook).toEqual(outlook);
  mockFetch(200, { map });
  expect((await fetchEvalMap("eval-1"))?.outlook).toBeUndefined();
  mockFetch(200, { map: null });
  expect(await fetchEvalMap("eval-1")).toBeNull();
});

/** One saved plan and the round document the app receives. */
function roundPlanDocument() {
  return {
    format: 1, rounds: [round("run-8")],
    details: [{ round: "run-8", app_round_id: "4576d795-72b3-5c29-ad66-320a4b334f38", plan_versions: 1 }],
    plans: [{
      round: "run-8", approved: null, problem: null, actions: [action("comment", "Comment")],
      versions: [{ version: 1, source: "draft", at: at(2), withheld: null }],
    }],
    plan_texts: [{ round: "run-8", version: 1, text: "### R1 Checkout", points: [{ item: "R1", line: 0 }] }],
    comments: [], comment_texts: [], pull_requests: [],
  };
}

it("reads the saved repository from the app round GET and ignores a hosted comment location", async () => {
  const repository = { full_name: "example/original", folder: "deep/evals", commit: "f".repeat(40) };
  const body = roundPlanDocument();
  const calls = mockFetch(200, { ...body, round_repository: repository });
  expect((await fetchRoundPlan(WF, "run-8")).repository).toEqual(repository);
  expect((await savePlanComment(WF, "run-8", "R1", "")).repository).toBeUndefined();
  expect(calls).toHaveLength(2);
  mockFetch(200, { ...body, round_repository: null });
  expect((await fetchRoundPlan(WF, "run-8")).repository).toBeUndefined();
});

it("carries the service plan summary through both round and comment replies", async () => {
  const body = roundPlanDocument();
  const summary = "1 plan version, not approved";
  const calls = mockFetch(200, {
    ...body,
    details: [{ ...body.details[0], plan_version_summary: summary }],
  });
  const read = await fetchRoundPlan(WF, "run-8");
  const comment = await savePlanComment(WF, "run-8", "R1", "");
  expect([read.planVersionSummary, comment.planVersionSummary]).toEqual([summary, summary]);
  expect(calls).toHaveLength(2);
});

it("accepts the service summary for an explicitly empty round", async () => {
  const summary = "0 plan versions, not approved";
  mockFetch(200, {
    ...roundPlanDocument(),
    plans: [],
    plan_texts: [],
    details: [{ round: "run-8", plan_versions: 0, plan_version_summary: summary }],
  });
  expect((await fetchRoundPlan(WF, "run-8")).planVersionSummary).toBe(summary);
});

it.each([
  ["legacy detail", { round: "run-8", plan_versions: 1 }],
  ["wrong round", { round: "run-9", plan_versions: 1, plan_version_summary: "1 plan version, not approved" }],
  ["wrong count", { round: "run-8", plan_versions: 0, plan_version_summary: "0 plan versions, not approved" }],
  ["wrong approval", { round: "run-8", plan_versions: 1, approved: 1, plan_version_summary: "1 plan version, version 1 approved" }],
  ["invalid summary", { round: "run-8", plan_versions: 1, plan_version_summary: 1 }],
])("keeps the plan readable when the detail has a %s", async (_case, detail) => {
  mockFetch(200, { ...roundPlanDocument(), details: [detail] });
  const plan = await fetchRoundPlan(WF, "run-8");
  expect(plan.planVersionSummary).toBeUndefined();
  expect(plan.versions[0]?.text).toBe("### R1 Checkout");
});

it("does not accept an empty summary in place of a plan for another round", async () => {
  const body = roundPlanDocument();
  mockFetch(200, {
    ...body,
    plans: [{ ...body.plans[0], round: "run-9" }],
    plan_texts: [],
    details: [{ round: "run-8", plan_versions: 0, plan_version_summary: "0 plan versions, not approved" }],
  });
  expect((await fetchRoundPlan(WF, "run-8")).planVersionSummary).toBeUndefined();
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
      run("tuesday", { lane: "web", saved_at: at(12), round: null, rounds: [], waiting: { summary: "It waits.", code: "balance", last_attempt: null } }),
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

  // A note that names no attempt sends null, and the document still reads.
  expect(records.runs?.find((each) => each.folder === "tuesday")?.waiting).toEqual({ summary: "It waits.", code: "balance", lastAttempt: undefined });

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

it.each([
  { name: "supplied", ids: ["run-6", "round.7"], expected: ["run-6", "round.7"] },
  { name: "empty", ids: [], expected: [] },
  { name: "omitted", ids: undefined, expected: null },
  { name: "malformed", ids: [4], expected: [] },
])("reads $name IDs only from replan's runs input", async ({ ids, expected }) => {
  const choices = { name: "mode", type: "choice", required: false, choices: ["fast"], round_ids: ["wrong-input"] };
  mockFetch(200, {
    format: 1,
    workflows: [workflow({
      actions: [
        { ...action("master_now", "Plan the master now"), input: [choices] },
        {
          ...action("replan", "Plan the master again from the ticked plans"),
          enabled: false,
          why_not: "A master is already asked for",
          note: { summary: "Use the saved plans." },
          input: [
            choices,
            { name: "runs", type: "rounds", required: true, choices: null, round_ids: ids },
          ],
        },
      ],
    })],
    lanes: [],
    runs: [],
    rounds: [],
  });
  const records = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(records.workflow?.replan).toEqual({
    label: "Plan the master again from the ticked plans",
    note: "Use the saved plans.",
    enabled: false,
    whyNot: "A master is already asked for",
    choices: ["fast"],
    roundIds: expected,
  });
  expect(records.workflow?.masterNow).not.toHaveProperty("roundIds");
  expect(withoutStarts(records).workflow?.replan).toBeNull();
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

it("preserves ordered lane overrides with typed null and zero distinct from omitted and empty", async () => {
  const ordered = [
    laneOverride("linear", "Linear", null),
    laneOverride("group", "Grouping", "off"),
    laneOverride("model", "Model", "other"),
    laneOverride("builders", "Helper builders", 0),
    laneOverride("brief", "Brief", null),
  ];
  const calls = mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [lane("web", { overrides: ordered }), lane("api", { overrides: [] })],
    runs: [run("monday")],
    rounds: [round("r1")],
    tracker: [trackerRow("r1")],
  });
  const detail = recordsOf([await fetchWorkflowRefinement(WF)], WF);

  expect(calls).toHaveLength(1);
  expect(detail.lanes.find((l) => l.name === "web")?.overrides).toEqual(ordered);
  const builders = detail.lanes.find((l) => l.name === "web")?.overrides?.find((entry) => entry.name === "builders");
  const linear = detail.lanes.find((l) => l.name === "web")?.overrides?.find((entry) => entry.name === "linear");
  expect(builders?.value).toBe(0);
  expect(linear?.value).toBeNull();
  expect(detail.lanes.find((l) => l.name === "api")?.overrides).toEqual([]);
  expect(detail.tracker).toEqual([{ round: "r1", role: "newest", phase: "plan", at: at(5), queuedAt: null, prUrl: null }]);

  // Index and legacy detail omit overrides and map to null, distinct from [].
  mockFetch(200, [{ format: 1, workflows: [workflow()], lanes: [lane("web")] }]);
  const fromIndex = recordsOf(await fetchRefinementList(), WF);
  expect(fromIndex.lanes[0]?.overrides).toBeNull();

  mockFetch(200, { format: 1, workflows: [workflow()], lanes: [lane("web")], runs: [], rounds: [] });
  const fromLegacy = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(fromLegacy.lanes[0]?.overrides).toBeNull();
});

it("isolates lane overrides by workflow, keeps shared read-only overrides, and reflects cleared settings", async () => {
  mockFetch(200, {
    format: 1,
    workflows: [workflow({ id: WF, own: false, actions: [] }), workflow({ id: OTHER, own: false, actions: [] })],
    lanes: [
      lane("web", {
        workflow: WF,
        actions: [],
        overrides: [laneOverride("builders", "Helper builders", 0), laneOverride("linear", "Linear", null)],
      }),
      lane("web", {
        workflow: OTHER,
        actions: [],
        overrides: [laneOverride("builders", "Helper builders", 8)],
      }),
    ],
    runs: [],
    rounds: [],
  });
  const doc = await fetchWorkflowRefinement(WF);
  const forWf = recordsOf([doc], WF);
  const forOther = recordsOf([doc], OTHER);

  expect(forWf.lanes).toHaveLength(1);
  expect(forWf.lanes[0]?.switchAction).toBeNull();
  expect(forWf.lanes[0]?.groupAction).toBeNull();
  expect(forWf.lanes[0]?.overrides).toEqual([
    { name: "builders", label: "Helper builders", value: 0 },
    { name: "linear", label: "Linear", value: null },
  ]);
  expect(forOther.lanes).toHaveLength(1);
  expect(forOther.lanes[0]?.overrides).toEqual([{ name: "builders", label: "Helper builders", value: 8 }]);

  // After clearing lane settings, detail returns [] (present empty), not null.
  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [lane("web", { overrides: [] })],
    runs: [],
    rounds: [],
  });
  const cleared = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(cleared.lanes[0]?.overrides).toEqual([]);
});

it("preserves lane overrides across withoutStarts, switchLane, and group save re-read", async () => {
  const webOverrides = [laneOverride("group", "Grouping", "review"), laneOverride("builders", "Helper builders", 0)];
  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [
      lane("web", { on: true, actions: [action("switch", "On"), action("group", "Grouping")], overrides: webOverrides }),
      lane("off-empty", { on: false, actions: [action("switch", "On")], overrides: [] }),
      lane("off-legacy", { on: false, actions: [action("switch", "On")] }),
    ],
    runs: [],
    rounds: [],
  });
  const owner = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  const stripped = withoutStarts(owner);

  expect(stripped.lanes.find((l) => l.name === "web")?.overrides).toEqual(webOverrides);
  expect(stripped.lanes.find((l) => l.name === "off-empty")?.switchAction).toBeNull();
  expect(stripped.lanes.find((l) => l.name === "off-empty")?.overrides).toEqual([]);
  expect(stripped.lanes.find((l) => l.name === "off-legacy")?.switchAction).toBeNull();
  expect(stripped.lanes.find((l) => l.name === "off-legacy")?.overrides).toBeNull();

  // switchLane returns a workflow detail document whose lanes[].overrides are kept verbatim.
  const switchCalls = mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [lane("web", { on: true, overrides: webOverrides })],
    runs: [],
    rounds: [],
  });
  const switched = recordsOf([await switchLane(WF, "web", true)], WF);
  expect(switchCalls).toHaveLength(1);
  expect(switchCalls[0]).toContain(`/refinement/workflows/${WF}/switch`);
  expect(switched.lanes[0]?.overrides).toEqual(webOverrides);

  // Saving group followed by workflow detail re-read preserves the updated overrides list.
  const groupCalls = mockFetch(200, { format: 1, settings: [], setting_texts: [] });
  await saveRefinementSetting(WF, "group", "off", "web");
  expect(groupCalls).toHaveLength(1);
  expect(groupCalls[0]).toContain(`/refinement/workflows/${WF}/settings/group`);

  const updated = [laneOverride("group", "Grouping", "off"), laneOverride("builders", "Helper builders", 0)];
  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [lane("web", { grouping: "off", overrides: updated })],
    runs: [],
    rounds: [],
  });
  const afterGroup = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(afterGroup.lanes[0]?.grouping).toBe("off");
  expect(afterGroup.lanes[0]?.overrides).toEqual(updated);
});

it("ignores future fields on lane overrides and rejects malformed override payloads", async () => {
  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [
      lane("web", {
        future_lane_key: "keep",
        overrides: [laneOverride("builders", "Helper builders", 0, { future_override_key: "ignored" })],
      }),
    ],
    runs: [],
    rounds: [],
  });
  const parsed = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(parsed.lanes[0]?.overrides).toEqual([{ name: "builders", label: "Helper builders", value: 0 }]);

  const malformed: unknown[] = [
    null,
    "not-a-list",
    [{ label: "Helper builders", value: 0 }],
    [{ name: "builders", value: 0 }],
    [{ name: "builders", label: "Helper builders" }],
    [{ name: "builders", label: "Helper builders", value: true }],
    [{ name: "builders", label: "Helper builders", value: { nested: 1 } }],
    [{ name: "builders", label: "Helper builders", value: -1 }],
    [{ name: "builders", label: "Helper builders", value: 1.5 }],
  ];
  for (const overrides of malformed) {
    mockFetch(200, {
      format: 1,
      workflows: [workflow()],
      lanes: [lane("web", { overrides })],
      runs: [],
      rounds: [],
    });
    await expect(fetchWorkflowRefinement(WF)).rejects.toThrow();
  }
});

/** Build a Refine action record with explicit input metadata. */
function refineAction(input: unknown[], over: Record<string, unknown> = {}) {
  return { id: "refine", label: "Refine this run", enabled: true, why_not: null, input, ...over };
}

/** Stub global fetch to capture each request URL, method, and raw body string. */
function captureFetch(status = 200, body: unknown = { format: 1, workflows: [], lanes: [], runs: [], rounds: [] }) {
  const calls: { url: string; method: string; rawBody: string | null }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({
        url: String(input),
        method: init?.method ?? "GET",
        rawBody: typeof init?.body === "string" ? init.body : null,
      });
      return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

it("projects acceptsAgent on Refine only from an optional agent input and keeps disabled and legacy actions intact", async () => {
  const optionalAgent = { name: "agent", type: "agent", choices: null, required: false };
  const why = "This run's round is still being planned";
  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [
      lane("web", {
        actions: [
          {
            id: "group",
            label: "Grouping",
            enabled: true,
            why_not: null,
            input: [{ name: null, type: 123, choices: ["on", "review", "off"], required: "no" }],
          },
        ],
      }),
    ],
    runs: [
      run("enabled-current", { actions: [refineAction([optionalAgent])] }),
      run("disabled-current", {
        actions: [
          refineAction([optionalAgent], {
            label: "Refine again",
            enabled: false,
            why_not: why,
            note: { summary: "Uses the saved run." },
          }),
        ],
      }),
      run("mixed-inputs", {
        actions: [
          refineAction([
            { name: "mode", type: "choice", choices: ["fast", "deep"], required: true },
            optionalAgent,
          ]),
        ],
      }),
      run("legacy-empty", { actions: [refineAction([])] }),
      run("legacy-null", { actions: [refineAction([{ choices: null }])] }),
      run("legacy-choices", { actions: [refineAction([{ choices: ["a", "b"] }])] }),
      run("missing-required", { actions: [refineAction([{ name: "agent", type: "agent", choices: null }])] }),
      run("required-agent", { actions: [refineAction([{ name: "agent", type: "agent", choices: null, required: true }])] }),
      run("wrong-name", { actions: [refineAction([{ name: "other", type: "agent", choices: null, required: false }])] }),
      run("wrong-type", { actions: [refineAction([{ name: "agent", type: "choice", choices: ["claude"], required: false }])] }),
      run("nonstandard-meta", {
        actions: [refineAction([{ name: null, type: 123, choices: ["x"], required: "no" }])],
      }),
    ],
    rounds: [],
  });

  const records = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  const byFolder = new Map(records.runs?.map((each) => [each.folder, each.refine]));

  expect(records.lanes[0]?.groupAction?.choices).toEqual(["on", "review", "off"]);
  expect(byFolder.get("enabled-current")).toEqual({
    label: "Refine this run",
    note: null,
    enabled: true,
    whyNot: null,
    choices: [],
    acceptsAgent: true,
  });
  expect(byFolder.get("disabled-current")).toEqual({
    label: "Refine again",
    note: "Uses the saved run.",
    enabled: false,
    whyNot: why,
    choices: [],
    acceptsAgent: true,
  });
  expect(byFolder.get("mixed-inputs")).toEqual({
    label: "Refine this run",
    note: null,
    enabled: true,
    whyNot: null,
    choices: ["fast", "deep"],
    acceptsAgent: true,
  });
  expect(byFolder.get("legacy-empty")?.acceptsAgent).toBe(false);
  expect(byFolder.get("legacy-null")?.acceptsAgent).toBe(false);
  expect(byFolder.get("legacy-choices")).toMatchObject({ choices: ["a", "b"], acceptsAgent: false });
  expect(byFolder.get("missing-required")?.acceptsAgent).toBe(false);
  expect(byFolder.get("required-agent")?.acceptsAgent).toBe(false);
  expect(byFolder.get("wrong-name")?.acceptsAgent).toBe(false);
  expect(byFolder.get("wrong-type")).toMatchObject({ choices: ["claude"], acceptsAgent: false });
  expect(byFolder.get("nonstandard-meta")).toMatchObject({ choices: ["x"], acceptsAgent: false });
});

it("never grants acceptsAgent on other actions and honors withoutStarts and absent actions", async () => {
  const optionalAgent = { name: "agent", type: "agent", choices: null, required: false };
  mockFetch(200, {
    format: 1,
    workflows: [
      workflow({
        actions: [
          { ...action("master_now", "Plan the master now"), input: [optionalAgent] },
          { ...action("replan", "Plan the master again"), input: [optionalAgent] },
        ],
      }),
    ],
    lanes: [
      lane("web", {
        actions: [
          { ...action("switch", "On"), input: [optionalAgent] },
          { ...action("group", "Grouping"), input: [optionalAgent] },
        ],
      }),
    ],
    runs: [
      run("monday", {
        actions: [
          refineAction([optionalAgent]),
          { ...action("mark_refined", "Refined"), input: [optionalAgent] },
        ],
      }),
      run("shared", { actions: [] }),
    ],
    rounds: [
      round("r1", {
        actions: [
          { ...action("retry_build", "Retry build"), input: [optionalAgent] },
          { ...action("retry_pull_request", "Retry PR"), input: [optionalAgent] },
        ],
      }),
    ],
  });

  const owner = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  const monday = owner.runs?.find((each) => each.folder === "monday");
  const shared = owner.runs?.find((each) => each.folder === "shared");

  expect(monday?.refine?.acceptsAgent).toBe(true);
  expect(monday?.mark).not.toBeNull();
  for (const other of [
    monday?.mark,
    owner.workflow?.masterNow,
    owner.workflow?.replan,
    owner.lanes[0]?.switchAction,
    owner.lanes[0]?.groupAction,
    owner.rounds?.[0]?.retryBuild,
    owner.rounds?.[0]?.retryPullRequest,
  ]) {
    expect(other).not.toBeNull();
    expect("acceptsAgent" in (other as object)).toBe(false);
  }
  expect(shared?.refine).toBeNull();
  expect(shared?.mark).toBeNull();
  expect(owner.runs?.find((each) => each.folder === "unknown-folder")).toBeUndefined();

  const stripped = withoutStarts(owner);
  expect(stripped.runs?.find((each) => each.folder === "monday")?.refine).toBeNull();
  const strippedMark = stripped.runs?.find((each) => each.folder === "monday")?.mark;
  expect(strippedMark).not.toBeNull();
  expect("acceptsAgent" in (strippedMark as object)).toBe(false);
});

it("sends optional AgentPick on refineRun only, omits agent when absent, and leaves seen and markRun unchanged", async () => {
  const calls = captureFetch();
  const pressed: PressedRun = { lane: "web", run: "monday" };

  await refineRun(WF, pressed, "run-8");
  await refineRun(WF, pressed, null, undefined);
  await refineRun(WF, pressed, "run-8", null);
  await refineRun(WF, pressed, "run-8", { cli: "agy", model: "gemini-4-neon", effort: "high" });
  await refineRun(WF, pressed, null, { cli: "claude", model: "", effort: "" });
  const widerRun = { lane: "web", run: "monday", extra: "drop-me" } as PressedRun;
  const widerAgent = { cli: "codex", model: "gpt-6.2-sol", effort: "", extra: "drop-me" } as AgentPick;
  await refineRun(WF, widerRun, "run-9", widerAgent);
  await markRun(WF, pressed, true);

  expect(calls).toHaveLength(7);
  for (const call of calls.slice(0, 6)) {
    expect(call.method).toBe("POST");
    expect(call.url).toContain(`/refinement/workflows/${WF}/refine`);
  }
  expect(calls[6]?.method).toBe("POST");
  expect(calls[6]?.url).toContain(`/refinement/workflows/${WF}/mark`);

  const bodies = calls.map((call) => JSON.parse(call.rawBody ?? "null") as Record<string, unknown>);
  expect(bodies[0]).toEqual({ lane: "web", run: "monday", seen: "run-8" });
  expect("agent" in bodies[0]).toBe(false);
  expect(bodies[1]).toEqual({ lane: "web", run: "monday", seen: null });
  expect("agent" in bodies[1]).toBe(false);
  expect(bodies[2]).toEqual({ lane: "web", run: "monday", seen: "run-8" });
  expect("agent" in bodies[2]).toBe(false);
  expect(bodies[3]).toEqual({
    lane: "web",
    run: "monday",
    seen: "run-8",
    agent: { cli: "agy", model: "gemini-4-neon", effort: "high" },
  });
  expect(bodies[4]).toEqual({
    lane: "web",
    run: "monday",
    seen: null,
    agent: { cli: "claude", model: "", effort: "" },
  });
  expect(bodies[5]).toEqual({
    lane: "web",
    run: "monday",
    seen: "run-9",
    agent: { cli: "codex", model: "gpt-6.2-sol", effort: "" },
  });
  expect(bodies[6]).toEqual({ lane: "web", run: "monday", refined: true });
  expect("agent" in bodies[6]).toBe(false);
});

it("parses optional lane ordering with exact saved_at strings, maps omitted ordering to null, and preserves it across actions", async () => {
  const stepOrdering = {
    run: "r-step",
    run_id: "00000000-0000-4000-8000-000000000001",
    saved_at: "2026-12-20T10:00:00.123456+00:00",
    activity_ms: 1797951600000,
    future_ordering_key: "ignored",
  };
  const emptyOrdering = { run: null, run_id: null, saved_at: null, activity_ms: 0 };
  const otherOrdering = {
    run: "r-other",
    run_id: "00000000-0000-4000-8000-000000000099",
    saved_at: "2026-12-21T12:00:00.123789+00:00",
    activity_ms: 1797854400123,
  };

  mockFetch(200, {
    format: 1,
    workflows: [workflow({ id: WF }), workflow({ id: OTHER })],
    lanes: [
      lane("order_step_newer", { workflow: WF, actions: [action("switch", "On")], ordering: stepOrdering }),
      lane("order_no_runs", { workflow: WF, on: false, runs: 0, actions: [action("switch", "On")], ordering: emptyOrdering }),
      lane("order_legacy", { workflow: WF, actions: [] }),
      lane("order_step_newer", { workflow: OTHER, actions: [], ordering: otherOrdering }),
    ],
    runs: [],
    rounds: [],
  });
  const doc = await fetchWorkflowRefinement(WF);
  const forWf = recordsOf([doc], WF);
  const forOther = recordsOf([doc], OTHER);

  expect(forWf.lanes.map((each) => each.name)).toEqual(["order_step_newer", "order_no_runs", "order_legacy"]);
  expect(forWf.lanes[0]?.ordering).toEqual({
    run: "r-step",
    runId: "00000000-0000-4000-8000-000000000001",
    savedAt: "2026-12-20T10:00:00.123456+00:00",
    activityMs: 1797951600000,
  });
  expect(forWf.lanes[1]?.ordering).toEqual({ run: null, runId: null, savedAt: null, activityMs: 0 });
  expect(forWf.lanes[2]?.ordering).toBeNull();
  expect(forOther.lanes[0]?.ordering).toEqual({
    run: "r-other",
    runId: "00000000-0000-4000-8000-000000000099",
    savedAt: "2026-12-21T12:00:00.123789+00:00",
    activityMs: 1797854400123,
  });

  // withoutStarts keeps ordering intact while stripping start actions.
  const stripped = withoutStarts(forWf);
  expect(stripped.lanes[0]?.ordering).toEqual(forWf.lanes[0]?.ordering);
  expect(stripped.lanes[1]?.switchAction).toBeNull();
  expect(stripped.lanes[1]?.ordering).toEqual({ run: null, runId: null, savedAt: null, activityMs: 0 });

  // switchLane returns a detail document whose lane ordering stays intact.
  mockFetch(200, {
    format: 1,
    workflows: [workflow()],
    lanes: [lane("order_step_newer", { ordering: stepOrdering })],
    runs: [],
    rounds: [],
  });
  const switched = recordsOf([await switchLane(WF, "order_step_newer", true)], WF);
  expect(switched.lanes[0]?.ordering).toEqual(forWf.lanes[0]?.ordering);

  // Index responses omit ordering and map it to null.
  mockFetch(200, [{ format: 1, workflows: [workflow()], lanes: [lane("order_step_newer")] }]);
  const fromIndex = recordsOf(await fetchRefinementList(), WF);
  expect(fromIndex.lanes[0]?.ordering).toBeNull();

  // Malformed ordering payloads are rejected.
  const malformed: unknown[] = [
    null,
    "bad",
    { run: "r", run_id: null, saved_at: null },
    { run: "r", run_id: null, saved_at: null, activity_ms: -1 },
    { run: "r", run_id: null, saved_at: null, activity_ms: 1.5 },
    { run: 42, run_id: null, saved_at: null, activity_ms: 0 },
    { run: null, run_id: 42, saved_at: null, activity_ms: 0 },
    { run: null, run_id: null, saved_at: 42, activity_ms: 0 },
  ];
  for (const ordering of malformed) {
    mockFetch(200, {
      format: 1,
      workflows: [workflow()],
      lanes: [lane("order_step_newer", { ordering })],
      runs: [],
      rounds: [],
    });
    await expect(fetchWorkflowRefinement(WF)).rejects.toThrow();
  }
});

it("parses workflow counts, active phases, and review lists across index, detail, legacy, shared, and malformed payloads", async () => {
  const sevenRun = workflow({
    id: WF,
    status: "working",
    lanes: 5,
    lanes_on: 4,
    runs: 7,
    open: 3,
    extra_workflow_key: "ignored",
    active: [{ kind: "lane", lane: "evals-prod", phase: "build_queued", future_item: true }],
    review: [],
  });
  const reviewAlongsideWork = workflow({
    id: OTHER,
    status: "working",
    lanes: 2,
    lanes_on: 2,
    runs: 2,
    open: 0,
    active: [{ kind: "lane", lane: "api", phase: "build_queued" }],
    review: [{ kind: "lane", lane: "web", extra_review: "ignored" }],
  });
  const masterPendingOnly = workflow({
    id: "f0000000-0000-4000-8000-000000000003",
    status: "working",
    lanes: 1,
    lanes_on: 1,
    runs: 1,
    open: 0,
    master_due: true,
    active: [{ kind: "master", lane: null, phase: "master_due" }],
    review: [],
  });
  const richMixed = workflow({
    id: "f0000000-0000-4000-8000-000000000004",
    own: false,
    status: "working",
    lanes: 6,
    lanes_on: 6,
    runs: 8,
    open: 1,
    active: [
      { kind: "lane", lane: "master", phase: "plan_queued" },
      { kind: "master", lane: null, phase: "planning" },
      { kind: "master", lane: null, phase: "master_due" },
      { kind: "custom", lane: "alpha", phase: "building" },
      { kind: "lane", lane: "epsilon", phase: "importing" },
      { kind: "future_kind", lane: null, phase: "future_phase" },
    ],
    review: [
      { kind: "lane", lane: "alpha", extra: 1 },
      { kind: "master", lane: null },
      { kind: "custom", lane: null },
    ],
    actions: [],
  });
  const idleNoLinkNoPr = workflow({
    id: "f0000000-0000-4000-8000-000000000005",
    status: "idle",
    lanes: 3,
    lanes_on: 3,
    runs: 3,
    open: 0,
    active: [],
    review: [],
  });

  mockFetch(200, [{ format: 1, workflows: [sevenRun, reviewAlongsideWork, masterPendingOnly, richMixed, idleNoLinkNoPr], lanes: [] }]);
  const listed = await fetchRefinementList();
  const first = recordsOf(listed, WF);
  const second = recordsOf(listed, OTHER);
  const third = recordsOf(listed, masterPendingOnly.id);
  const fourth = recordsOf(listed, richMixed.id);
  const fifth = recordsOf(listed, idleNoLinkNoPr.id);

  expect(first.workflow).toEqual({
    status: "working",
    problem: null,
    lanes: 5,
    lanesOn: 4,
    runs: 7,
    open: 3,
    hideOff: false,
    masterDue: false,
    active: [{ kind: "lane", lane: "evals-prod", phase: "build_queued" }],
    review: [],
    group: null,
    masterNow: null,
    replan: null,
  });
  expect(second.workflow).toMatchObject({
    status: "working",
    lanes: 2,
    lanesOn: 2,
    runs: 2,
    open: 0,
    active: [{ kind: "lane", lane: "api", phase: "build_queued" }],
    review: [{ kind: "lane", lane: "web" }],
  });
  expect(Object.keys(second.workflow?.review?.[0] ?? {})).toEqual(["kind", "lane"]);
  expect(Object.keys(first.workflow?.active?.[0] ?? {})).toEqual(["kind", "lane", "phase"]);
  expect(third.workflow).toMatchObject({
    status: "working",
    lanes: 1,
    lanesOn: 1,
    runs: 1,
    open: 0,
    masterDue: true,
    active: [{ kind: "master", lane: null, phase: "master_due" }],
    review: [],
  });
  expect(fourth.workflow).toMatchObject({
    status: "working",
    lanes: 6,
    lanesOn: 6,
    runs: 8,
    open: 1,
    active: [
      { kind: "lane", lane: "master", phase: "plan_queued" },
      { kind: "master", lane: null, phase: "planning" },
      { kind: "master", lane: null, phase: "master_due" },
      { kind: "custom", lane: "alpha", phase: "building" },
      { kind: "lane", lane: "epsilon", phase: "importing" },
      { kind: "future_kind", lane: null, phase: "future_phase" },
    ],
    review: [
      { kind: "lane", lane: "alpha" },
      { kind: "master", lane: null },
      { kind: "custom", lane: null },
    ],
    masterNow: null,
    replan: null,
  });
  expect(fifth.workflow).toMatchObject({
    status: "idle",
    lanes: 3,
    lanesOn: 3,
    runs: 3,
    open: 0,
    active: [],
    review: [],
  });
  expect(withoutStarts(first).workflow).toEqual(first.workflow);

  // Zero counts and explicit empty active/review stay distinct from omitted legacy fields.
  mockFetch(200, {
    format: 1,
    workflows: [workflow({ status: "idle", lanes: 0, lanes_on: 0, runs: 0, open: 0, active: [], review: [] })],
    lanes: [],
    runs: [],
    rounds: [],
  });
  const zeros = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(zeros.workflow).toMatchObject({ lanes: 0, lanesOn: 0, runs: 0, open: 0, active: [], review: [] });

  // Legacy payloads omitting lanes, open, active, and review map omitted fields to null.
  const legacyWf = workflow({ status: "working" }) as Record<string, unknown>;
  delete legacyWf.lanes;
  delete legacyWf.open;
  mockFetch(200, [{ format: 1, workflows: [legacyWf], lanes: [] }]);
  const legacy = recordsOf(await fetchRefinementList(), WF);
  expect(legacy.workflow).toMatchObject({ lanes: null, lanesOn: 1, runs: 1, open: null, active: null, review: null });
  expect(withoutStarts(legacy).workflow).toMatchObject({ lanes: null, open: null, active: null, review: null });

  // switchLane preserves workflow counts, active phases, and review lists from its detail reply.
  mockFetch(200, { format: 1, workflows: [sevenRun], lanes: [lane("evals-prod")], runs: [], rounds: [] });
  const switched = recordsOf([await switchLane(WF, "evals-prod", true)], WF);
  expect(switched.workflow).toEqual(first.workflow);

  // Existing lanes_on and runs fields preserve z.number() wire acceptance.
  mockFetch(200, [{ format: 1, workflows: [workflow({ lanes_on: -1, runs: 1.5 })], lanes: [] }]);
  const existingNumeric = recordsOf(await fetchRefinementList(), WF);
  expect(existingNumeric.workflow).toMatchObject({ lanesOn: -1, runs: 1.5 });

  // Malformed optional counts, active items, and review items are rejected.
  const malformed: Record<string, unknown>[] = [
    { lanes: -1 },
    { lanes: 1.5 },
    { lanes: null },
    { lanes: "5" },
    { open: -1 },
    { open: 0.5 },
    { open: null },
    { active: null },
    { active: "bad" },
    { active: [{ kind: "lane", lane: "web" }] },
    { active: [{ kind: "lane", lane: 42, phase: "building" }] },
    { active: [{ kind: 1, lane: "web", phase: "building" }] },
    { active: [{ kind: "lane", lane: "web", phase: 1 }] },
    { review: null },
    { review: "bad" },
    { review: [{ kind: "lane" }] },
    { review: [{ kind: "lane", lane: 42 }] },
    { review: [{ kind: 1, lane: "web" }] },
  ];
  for (const over of malformed) {
    mockFetch(200, [{ format: 1, workflows: [workflow(over)], lanes: [] }]);
    await expect(fetchRefinementList()).rejects.toThrow();
  }
});

const LIBRARY_TASK = "cd14d2fa-f954-5a59-9c54-2d8aba279e27";
const LIBRARY_EVAL = "eval-library-1";

/** One library task in the service's record format. */
function libraryTask(over: Record<string, unknown> = {}) {
  return {
    id: LIBRARY_TASK,
    eval: LIBRARY_EVAL,
    name: "close_duplicates",
    org: "acme",
    type: "mac",
    status: "held",
    reason: { code: "gate_held", summary: "Waits for your decision." },
    setup: { missing: 2, next: 1 },
    created_at: at(23),
    updated_at: at(24),
    project: {
      key: "example/notes",
      label: "Notes",
      repository: "example/notes",
      workflow: "shop",
      workflow_name: "Shop",
      lane: "web",
      skill: "notes",
      folder: "skills/notes",
    },
    round: "run-1",
    refinements: ["run-2"],
    retry_of: "eval-0",
    from_map: "eval-map",
    previous: "task-0",
    variation_of: null,
    has_map: true,
    map_eval: "eval-map",
    published: true,
    publications: [
      {
        repository: "example/notes",
        repository_id: 47,
        branch: "task-close",
        commit: "abc1234",
        path: "evals/close",
        pull_request: PR,
        action: "accept",
        at: at(24),
        unconfirmed: false,
      },
    ],
    files: { status: "available", count: 3, binary_count: 1, truncated_count: 0, archive: "available" },
    ...over,
  };
}

/** One collapsed project summary in the service's record format. */
function libraryProject(over: Record<string, unknown> = {}) {
  return {
    key: "example/notes",
    label: "Notes",
    repository: "example/notes",
    workflow: "shop",
    workflow_name: "Shop",
    task_count: 2,
    latest_at: at(24),
    ...over,
  };
}

/** One Eval library detail document in the service's record format. */
function libraryDetail() {
  return {
    format: 1,
    library_tasks: [libraryTask()],
    evals: [{
      id: LIBRARY_EVAL,
      status: "held",
      map_only: false,
      type: "mac",
      label: "Ticket triage",
      builder: { cli: "codex", model: "model-a", effort: "high" },
      created_at: at(23),
      ended_at: at(24),
      cancel_requested_at: null,
      stages: [{ code: "gates", state: "done", task: "close_duplicates", round: 1, of: 1 }],
      round: null,
      retry_of: "eval-0",
      from_map: null,
      failure: null,
      attempts: [],
      actions: [],
    }],
    tasks: [{
      id: "3f1c2a9e-0000-5000-8000-000000000001",
      eval: LIBRARY_EVAL,
      name: "close_duplicates",
      org: "acme",
      previous: null,
      push_blocked: null,
      status: "held",
      reason: null,
      setup: { missing: 0, next: 0 },
      decision: null,
      actions: [],
    }],
    gates: [{
      eval: LIBRARY_EVAL,
      task: "close_duplicates",
      task_id: "3f1c2a9e-0000-5000-8000-000000000001",
      number: 1,
      status: "held",
      reason: { code: "gate_held", summary: "Waits for your decision." },
      trials: [],
      checks: {
        lint: { status: "not_run", count: 0, rules: [] },
        check: [],
        analyze: [],
        report: [],
      },
      advisories: [],
      refinement: null,
    }],
    library_files: [{ path: "instruction.md", size: 12, binary: false, truncated: false }],
  };
}

it("reads the Eval library page, projects and every forwarded filter", async () => {
  const calls = mockFetch(200, {
    format: 1,
    library_tasks: [libraryTask()],
    library_projects: [libraryProject()],
    total: 5,
    next: LIBRARY_TASK,
  });

  const page = await fetchEvalLibrary(
    {
      q: "ticket triage",
      project: "example/notes",
      workflow: "shop",
      status: "held",
      published: "with_pr",
      files: "available",
      limit: 25,
    },
    LIBRARY_TASK,
  );

  const url = new URL(calls[0] ?? "", "http://localhost");
  expect(url.pathname).toBe("/api/ge/refinement/eval-library");
  expect(Object.fromEntries(url.searchParams)).toEqual({
    before: LIBRARY_TASK,
    q: "ticket triage",
    project: "example/notes",
    workflow: "shop",
    status: "held",
    published: "with_pr",
    files: "available",
    limit: "25",
  });
  expect(page.total).toBe(5);
  expect(page.next).toBe(LIBRARY_TASK);
  expect(page.projects).toEqual([{
    key: "example/notes",
    label: "Notes",
    repository: "example/notes",
    workflow: "shop",
    workflowName: "Shop",
    taskCount: 2,
    latestAt: at(24),
  }]);
  expect(page.tasks[0]).toMatchObject({
    id: LIBRARY_TASK,
    evalId: LIBRARY_EVAL,
    name: "close_duplicates",
    org: "acme",
    type: "mac",
    status: "held",
    reason: { code: "gate_held", summary: "Waits for your decision." },
    setup: { missing: 2, next: 1 },
    createdAt: at(23),
    updatedAt: at(24),
    project: {
      key: "example/notes",
      label: "Notes",
      repository: "example/notes",
      workflow: "shop",
      workflowName: "Shop",
      lane: "web",
      skill: "notes",
      folder: "skills/notes",
    },
    round: "run-1",
    refinements: ["run-2"],
    retryOf: "eval-0",
    fromMap: "eval-map",
    previous: "task-0",
    variationOf: null,
    hasMap: true,
    mapEval: "eval-map",
    published: true,
    publications: [{
      repository: "example/notes",
      repositoryId: 47,
      branch: "task-close",
      commit: "abc1234",
      path: "evals/close",
      pullRequest: PR,
      action: "accept",
      at: at(24),
      unconfirmed: false,
    }],
    files: { status: "available", count: 3, binaryCount: 1, truncatedCount: 0, archive: "available" },
  });
});

it("omits empty filters and encodes special characters in the Eval library list", async () => {
  const calls = mockFetch(200, {
    format: 1,
    library_tasks: [],
    library_projects: [],
    total: 0,
    next: null,
  });

  await fetchEvalLibrary({ q: "", project: "", workflow: "" });
  expect(calls[0]).toBe("/api/ge/refinement/eval-library");

  await fetchEvalLibrary({ q: "a & b #1" });
  const url = new URL(calls[1] ?? "", "http://localhost");
  expect(Object.fromEntries(url.searchParams)).toEqual({ q: "a & b #1" });
});

it("reads one Eval library task detail with its eval, task, gates and files", async () => {
  const calls = mockFetch(200, libraryDetail());

  const detail = await fetchEvalLibraryTask(LIBRARY_TASK);

  expect(calls[0]).toBe(`/api/ge/refinement/eval-library/${LIBRARY_TASK}`);
  expect(detail.task.id).toBe(LIBRARY_TASK);
  expect(detail.eval).toMatchObject({ id: LIBRARY_EVAL, label: "Ticket triage", status: "held", model: "model-a" });
  expect(detail.tasks).toEqual([expect.objectContaining({
    id: "3f1c2a9e-0000-5000-8000-000000000001",
    name: "close_duplicates",
    status: "held",
  })]);
  expect(detail.rounds).toEqual([expect.objectContaining({
    taskId: "3f1c2a9e-0000-5000-8000-000000000001",
    number: 1,
    status: "held",
    reason: "Waits for your decision.",
    code: "gate_held",
  })]);
  expect(detail.files).toEqual([{ path: "instruction.md", size: 12, binary: false, truncated: false }]);
  expect(refinementKeys.evalLibraryAll("u1")).toEqual(["refinement-eval-library", "u1"]);
  expect(refinementKeys.evalLibraryTask("u1", LIBRARY_TASK)).toEqual(["refinement-eval-library-task", "u1", LIBRARY_TASK]);
});

it("accepts optional withheld flags on library files and task file reads", async () => {
  const payload = libraryDetail();
  payload.library_files = [{ path: "secret.txt", size: 16, binary: false, truncated: false, withheld: true } as never];
  mockFetch(200, payload);
  const detail = await fetchEvalLibraryTask(LIBRARY_TASK);
  expect(detail.files).toEqual([{ path: "secret.txt", size: 16, binary: false, truncated: false, withheld: true }]);

  mockFetch(200, { binary: false, truncated: false, text: null, withheld: true });
  await expect(fetchTaskFile(LIBRARY_EVAL, LIBRARY_TASK, "secret.txt")).resolves.toEqual({
    binary: false,
    truncated: false,
    text: null,
    withheld: true,
  });
});

it("retains builder CLI, round reference, task previous, step scores, trial model, seat CLI/model, and criteria", async () => {
  const populated = {
    id: "eval-1",
    status: "held",
    map_only: false,
    type: "mac",
    label: "Ticket triage",
    builder: { cli: "codex", model: "gpt-5", effort: "high" },
    created_at: at(10),
    ended_at: at(11),
    cancel_requested_at: null,
    stages: [{ code: "gates", state: "done", task: "close_duplicates", round: 1, of: 3, started_at: at(10), ended_at: at(11) }],
    round: "run-round-7",
    retry_of: "eval-0",
    from_map: null,
    failure: null,
    attempts: [],
    actions: [],
  };
  const taskId = "3f1c2a9e-0000-5000-8000-000000000001";
  const prevId = "3f1c2a9e-0000-5000-8000-000000000000";
  const doc = {
    format: 1,
    evals: [populated],
    tasks: [{
      id: taskId, eval: "eval-1", name: "close_duplicates", org: "acme", previous: prevId,
      push_blocked: null, status: "held", reason: null, setup: null, decision: null, actions: [],
    }],
    gates: [{
      eval: "eval-1",
      task: "close_duplicates",
      task_id: taskId,
      number: 1,
      status: "held",
      reason: null,
      trials: [
        {
          agent: "nop",
          status: "scored",
          scores: [{ dimension: "reward", value: 0 }],
          steps: [[{ dimension: "reward", value: 0 }], [{ dimension: "reward", value: 0 }]],
          seats: [],
          model: null,
          seconds: null,
          cost: null,
          criteria: [],
        },
        {
          agent: "oracle",
          status: "scored",
          scores: [{ dimension: "reward", value: 0.75 }],
          steps: [[{ dimension: "reward", value: 0.5 }], [{ dimension: "reward", value: 1 }]],
          seats: [],
          model: null,
          seconds: null,
          cost: null,
          criteria: [],
        },
        {
          agent: "team",
          status: "scored",
          scores: [{ dimension: "reward", value: 0.5 }],
          steps: [],
          seats: [{ seat: "lead", cli: "claude", model: "model-x", exit: 0, trajectory: true }],
          model: "team-model",
          seconds: 90,
          cost: 0.42,
          criteria: [{ dimension: "reward", name: "triaged", value: 0.5, weight: 1 }],
        },
      ],
      checks: { lint: { status: "clean", count: 0, rules: [] }, check: [], analyze: [], report: [] },
      advisories: [],
      refinement: null,
    }],
  };

  mockFetch(200, { format: 1, evals: [populated], next: null });
  const list = await fetchEvals();
  expect(list.evals[0]?.builderCli).toBe("codex");
  expect(list.evals[0]?.round).toBe("run-round-7");

  mockFetch(200, doc);
  const detail = await fetchEval("eval-1");
  expect(detail.eval.builderCli).toBe("codex");
  expect(detail.eval.round).toBe("run-round-7");
  expect(detail.tasks[0]?.previous).toBe(prevId);
  expect(detail.rounds[0]?.trials[0]?.steps).toEqual([[{ dimension: "reward", value: 0 }], [{ dimension: "reward", value: 0 }]]);
  expect(detail.rounds[0]?.trials[1]?.steps).toEqual([[{ dimension: "reward", value: 0.5 }], [{ dimension: "reward", value: 1 }]]);
  expect(detail.rounds[0]?.trials[2]?.model).toBe("team-model");
  expect(detail.rounds[0]?.trials[2]?.seats[0]).toEqual({ seat: "lead", cli: "claude", model: "model-x", exit: 0, trajectory: true });
  expect(detail.rounds[0]?.trials[2]?.criteria).toEqual([{ dimension: "reward", name: "triaged", value: 0.5, weight: 1 }]);
});

it("keeps older eval list and detail records readable when new fields are null or omitted", async () => {
  const legacyEval = {
    id: "eval-legacy",
    status: "done",
    map_only: false,
    type: "single",
    label: "Legacy eval",
    builder: { model: "model-old", effort: "" },
    created_at: at(1),
    retry_of: null,
    from_map: null,
    failure: null,
    attempts: [],
    actions: [],
  };
  mockFetch(200, { format: 1, evals: [legacyEval], next: null });
  const list = await fetchEvals();
  expect(list.evals[0]?.builderCli).toBeNull();
  expect(list.evals[0]?.round).toBeNull();

  mockFetch(200, {
    format: 1,
    evals: [{ ...legacyEval, round: null }],
    tasks: [{
      id: "task-legacy", name: "old_task", status: "no_gate", reason: null, setup: null, decision: null, actions: [],
    }],
    gates: [{
      task: "old_task",
      task_id: "task-legacy",
      number: 1,
      status: "accepted",
      reason: null,
      trials: [{
        agent: "team",
        status: "scored",
        scores: [{ dimension: "reward", value: 1 }],
        seats: [{ seat: "lead", exit: 0, trajectory: true }],
        seconds: 10,
        cost: null,
      }],
      checks: { lint: { status: "clean", count: 0, rules: [] }, check: [], analyze: [], report: [] },
      advisories: [],
      refinement: null,
    }],
  });
  const detail = await fetchEval("eval-legacy");
  expect(detail.eval.builderCli).toBeNull();
  expect(detail.eval.round).toBeNull();
  expect(detail.tasks[0]?.previous).toBeNull();
  expect(detail.rounds[0]?.trials[0]?.steps).toBeUndefined();
  expect(detail.rounds[0]?.trials[0]?.model).toBeUndefined();
  expect(detail.rounds[0]?.trials[0]?.seats[0]?.cli).toBeUndefined();
  expect(detail.rounds[0]?.trials[0]?.criteria).toBeUndefined();
});

it("exposes setup decisions only on setup_draft tasks and forwards confirmed targets", async () => {
  expect(DECISIONS).toContain("setup");
  const evalId = "eval-0123456789ab";
  const setupTaskId = "setup:lead/attempt-1";
  const heldTaskId = "task-held-1";
  const baseEval = {
    id: evalId,
    status: "done",
    map_only: false,
    type: "mac",
    label: "Team setup",
    builder: { model: "model-a", effort: "high" },
    created_at: at(1),
    retry_of: null,
    from_map: null,
    failure: null,
    attempts: [],
    actions: [],
  };
  mockFetch(200, {
    format: 1,
    evals: [baseEval],
    tasks: [
      {
        id: setupTaskId,
        name: "setup_draft_one",
        status: "setup_draft",
        reason: { code: "setup_required", summary: "Missing setup." },
        setup: { missing: 2 },
        decision: {
          action: "setup",
          state: "failed",
          error: { code: "branch_taken", summary: "The branch has different commits." },
          pull_request: null,
          repository: "example-org/notes",
          branch: "eval-setup",
          shared: [],
        },
        actions: [{ id: "setup", label: "Retry setup PR", enabled: true, why_not: null, input: [] }],
      },
      {
        id: heldTaskId,
        name: "held_task",
        status: "held",
        reason: null,
        setup: null,
        decision: null,
        actions: [
          { id: "setup", label: "Push setup PR", enabled: true, why_not: null, input: [] },
          { id: "accept", label: "Accept (PR)", enabled: true, why_not: null, input: [] },
        ],
      },
    ],
    gates: [],
  });

  const detail = await fetchEval(evalId);
  expect(detail.tasks[0]?.buttons.map((b) => [b.id, b.label])).toEqual([["setup", "Retry setup PR"]]);
  expect(detail.tasks[0]?.decision?.action).toBe("setup");
  expect(detail.tasks[1]?.buttons.map((b) => b.id)).toEqual(["accept"]);

  const calls = captureFetch();
  await decideEvalTask(evalId, setupTaskId, {
    action: "setup",
    target: { repository: "example-org/notes", repository_id: 101, visibility: "private" },
  });
  expect(calls).toHaveLength(1);
  expect(calls[0]?.method).toBe("POST");
  expect(calls[0]?.url).toContain(`/refinement/evals/${evalId}/tasks/${encodeURIComponent(setupTaskId)}/decision`);
  expect(JSON.parse(calls[0]?.rawBody ?? "null")).toEqual({
    action: "setup",
    repository: "example-org/notes",
    repository_id: 101,
  });
});

it("reads editable variation settings without carrying launch inputs", async () => {
  const seed = {
    variation_of: LIBRARY_TASK, eval: "eval-0123456789abcdef", workflow: WF, round: "round-1",
    commit: null, folder: null, use_refinement_rubric: false, lint: false, mcps: ["notes"], repair_rounds: 0,
  };
  const calls = mockFetch(200, { format: 1, seed: { ...seed, roles: {}, state_pack: "prior", team_overrides: {}, live: true } });
  expect(await fetchEvalVariation(LIBRARY_TASK)).toEqual(seed);
  expect(calls).toEqual([`/api/ge/refinement/eval-library/${LIBRARY_TASK}/variation`]);
});

const manual = {
  host: "db.example.com", port: 5432, database: "board", login: "reader",
  password: "made-up", ca_certificate: null, tailnet_id: null,
};
const copy = { source_workflow_id: OTHER, source_lane: "", source_saved_at: at(5) };

it.each([manual, copy])("explains database save transport and gateway failures for %o", async (body) => {
  const send = vi.fn();
  vi.stubGlobal("fetch", send);
  for (const error of [new TypeError("private"), new DOMException("private", "AbortError"), new DOMException("private", "TimeoutError")]) {
    send.mockRejectedValueOnce(error);
    await expect(saveWorkflowDatabase(WF, body, "")).rejects.toMatchObject({
      name: "DatasetRequestError", message: "We couldn't reach the site. Check Settings → Databases before trying again.",
    });
  }
  for (const [status, text] of [[502, "<html>private"], [503, '{"detail":"private"}'], [504, ""]] as const) {
    send.mockResolvedValueOnce(new Response(text, { status }));
    await expect(saveWorkflowDatabase(WF, body, "mac")).rejects.toMatchObject({
      status, message: "The site didn't answer or is temporarily unavailable. Check Settings → Databases before trying again.",
    });
  }
});

it.each([
  [401, "private", "Sign in"], [403, "private", "permission"], [404, "private", "not found"],
  [409, "This lane is being deleted. Try again once cleanup finishes.", "lane is being deleted"],
  [409, "The saved database changed. Choose it again.", "Choose it again"],
  [409, "The destination changed. Check Settings → Databases before copying again.", "destination changed"],
  [422, "The server refused this login.", "refused this login"],
  [422, [{ msg: "Value error, choose the Tailscale key" }], "choose the Tailscale key"],
  [500, "private", "HTTP 500"], [409, "<html>private", "HTTP 409"], [422, "<html>private", "HTTP 422"],
] as const)("keeps database refusals distinct from an unreachable site (%i, %o)", async (status, detail, words) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail }, { status })));
  await expect(saveWorkflowDatabase(WF, copy, "")).rejects.toMatchObject({
    status, message: expect.stringContaining(words),
  });
});

it("fetches build-from-map form with workflow and posts strict build payload", async () => {
  const evalId = "eval-map-0123";
  expect(refinementKeys.evalBuildForm("u1", evalId)).toEqual(["refinement-eval", "u1", evalId, "build-form"]);
  mockFetch(200, {
    format: 1,
    workflow: WF,
    build_form: {
      parent: evalId,
      round: "shop-web-1",
      mapped: {
        repository: "acme/toolkit",
        folder: "plugins/shop",
        commit: "abc1234",
        must_do: "Check order",
        scenarios: "Late webhook",
        success_criteria: "Order settled",
        network: "open",
        mcps: ["ORDER_API"],
        use_refinement_rubric: true,
        members: ["lead", "worker"],
        runs: ["mac/run-1"],
        team_timeout_seconds: 900,
      },
      fields: [{ name: "max_tasks", type: "number", label: "Tasks per source", help: "", choices: null, default: null, minimum: 1 }],
      roles: [{ role: "builder", label: "Builder", default: "codex", clis: [{ value: "codex", label: "Codex", efforts: ["high"], model: "m1", effort: "high" }] }],
      time_limits_help: "In minutes.",
      actions: [{ id: "start", label: "Build from this map" }],
      refused: null,
    },
  });

  const form = await fetchEvalBuildForm(evalId);
  expect(form.workflow).toBe(WF);
  expect(form.round).toBe("shop-web-1");
  expect(form.mapped?.team_timeout_seconds).toBe(900);
  expect(form.refused).toBeNull();

  mockFetch(200, {
    format: 1,
    workflow: WF,
    build_form: {
      parent: evalId,
      round: "shop-web-1",
      mapped: null,
      fields: [],
      roles: [],
      time_limits_help: "",
      actions: [],
      refused: { code: "map_changed", summary: "The saved map no longer matches its inputs. Map the workflow again." },
    },
  });
  const refused = await fetchEvalBuildForm(evalId);
  expect(refused.mapped).toBeNull();
  expect(refused.refused?.code).toBe("map_changed");

  const calls = captureFetch(200, { evals: [{ id: "eval-child-99" }] });
  const childId = await buildEvalFromMap(evalId, {
    id: "8516ff07-324e-4bec-b0cc-4f2f096dcdaa",
    roles: { builder: { cli: "codex", model: "m1", effort: "high" } },
    max_tasks: 2,
    lint: true,
    check: false,
  });
  expect(childId).toBe("eval-child-99");
  expect(calls).toHaveLength(1);
  expect(calls[0]?.method).toBe("POST");
  expect(calls[0]?.url).toContain(`/refinement/evals/${evalId}/build`);
  expect(JSON.parse(calls[0]?.rawBody ?? "null")).toEqual({
    id: "8516ff07-324e-4bec-b0cc-4f2f096dcdaa",
    roles: { builder: { cli: "codex", model: "m1", effort: "high" } },
    max_tasks: 2,
    lint: true,
    check: false,
  });
});

it("keeps Batch launches on the run or round that owns them", async () => {
  mockFetch(200, {
    format: 1, workflows: [workflow()], lanes: [lane("web")],
    runs: [
      run("incoming", { importing_since: at(2), refined: false, refined_at: null, refined_by: null, launch_phase: "SCHEDULED" }),
      run("monday", { round: "run-8", rounds: ["run-8"] }),
    ],
    rounds: [round("run-8", { status: "building", launch_phase: "RUNNING", pid: 42 })],
  });
  const records = recordsOf([await fetchWorkflowRefinement(WF)], WF);
  expect(records.runs?.map((row) => [row.launchPhase, row.pid])).toEqual([["SCHEDULED", undefined], [undefined, undefined]]);
  expect(records.rounds?.[0]).toMatchObject({ launchPhase: "RUNNING", pid: 42 });
});

it("keeps Batch worker details through plan reads and comment replies", async () => {
  mockFetch(200, { ...roundPlanDocument(), rounds: [round("run-8", { status: "planning", launch_phase: "RUNNING", pid: 1 })] });
  const replies = [await fetchRoundPlan(WF, "run-8"), await savePlanComment(WF, "run-8", "R1", "")];
  expect(replies.map((row) => [row.launchPhase, row.pid])).toEqual([["RUNNING", 1], ["RUNNING", 1]]);
});

it.each([{ launch_phase: "DONE" }, { pid: 0 }, { pid: 1.5 }])("rejects an invalid Batch field %j", async (fields) => {
  mockFetch(200, { ...roundPlanDocument(), rounds: [round("run-8", fields)] });
  await expect(fetchRoundPlan(WF, "run-8")).rejects.toThrow();
});

const ARTIFACT_REV = "a".repeat(64);

it("reads saved eval artifact list, manifest with both pack tables, and file preview", async () => {
  const listCalls = mockFetch(200, {
    format: 1,
    items: [{
      section: "state-packs",
      id: "pack.v1",
      name: "Pack One",
      description: "Saved pack",
      source: { kind: "state_pack", id: "pack.v1" },
      updated_at: "2026-12-30T10:00:00Z",
      revision: ARTIFACT_REV,
      file_count: 2,
      total_bytes: 1024,
      availability: "saved",
      actions: ["preview", "archive"],
    }],
    counts: { "eval-plans": 0, edd: 0, "state-packs": 1, "eval-builds": 0, total: 1 },
    next: "cursor-2",
  });

  const page = await fetchEvalArtifacts({ section: "state-packs", q: "pack", limit: 20 }, "cursor-1");
  const listUrl = new URL(listCalls[0] ?? "", "http://localhost");
  expect(listUrl.pathname).toBe("/api/ge/refinement/eval-artifacts");
  expect(Object.fromEntries(listUrl.searchParams)).toEqual({
    section: "state-packs",
    q: "pack",
    before: "cursor-1",
    limit: "20",
  });
  expect(page.items[0]).toMatchObject({ section: "state-packs", id: "pack.v1", fileCount: 2, totalBytes: 1024 });
  expect(page.next).toBe("cursor-2");

  const detailCalls = mockFetch(200, {
    schema_version: 1,
    section: "state-packs",
    id: "pack.v1",
    name: "Pack One",
    description: "Saved pack",
    source: { kind: "state_pack", id: "pack.v1" },
    privacy: { sanitized: true },
    revision: ARTIFACT_REV,
    file_count: 2,
    total_bytes: 1024,
    created_at: "2026-12-29T10:00:00Z",
    saved_at: "2026-12-30T09:00:00Z",
    updated_at: "2026-12-30T10:00:00Z",
    files: { "initial_state/board.json": { bytes: 512, sha256: "1".repeat(64) } },
    scenario_files: { "scenario/advance.sh": { bytes: 512, sha256: "2".repeat(64), executable: true } },
  });
  const manifest = await fetchEvalArtifact("state-packs", "pack.v1");
  expect(detailCalls[0]).toBe("/api/ge/refinement/eval-artifacts/state-packs/pack.v1");
  expect(manifest.files).toEqual([{ path: "initial_state/board.json", bytes: 512, sha256: "1".repeat(64), executable: false }]);
  expect(manifest.scenarioFiles).toEqual([{ path: "scenario/advance.sh", bytes: 512, sha256: "2".repeat(64), executable: true }]);

  const fileCalls = mockFetch(200, {
    section: "state-packs",
    id: "pack.v1",
    revision: ARTIFACT_REV,
    path: "initial_state/board.json",
    size: 12,
    binary: false,
    truncated: false,
    withheld: false,
    text: "{\"ok\":true}",
  });
  const preview = await fetchEvalArtifactFile("state-packs", "pack.v1", ARTIFACT_REV, "initial_state/board.json");
  const fileUrl = new URL(fileCalls[0] ?? "", "http://localhost");
  expect(fileUrl.pathname).toBe("/api/ge/refinement/eval-artifacts/state-packs/pack.v1/file");
  expect(Object.fromEntries(fileUrl.searchParams)).toEqual({ revision: ARTIFACT_REV, path: "initial_state/board.json" });
  expect(preview.text).toBe("{\"ok\":true}");

  expect(evalArtifactPullCommand("state-packs", "pack.v1", ARTIFACT_REV)).toBe(
    `se eval pull 'state-packs' 'pack.v1' --revision '${ARTIFACT_REV}'`,
  );
  expect(evalArtifactPullCommand("state-items", "manual-1", ARTIFACT_REV)).toBe(
    `se eval pull 'state-items' 'manual-1' --revision '${ARTIFACT_REV}'`,
  );
  expect(isArtifactSection("eval-builds")).toBe(true);
  expect(isArtifactSection("state-items")).toBe(true);
  expect(isArtifactSection("bogus")).toBe(false);
  expect(refinementKeys.evalArtifactsAll("u1")).toEqual(["refinement-eval-artifacts", "u1"]);

  const optInCalls = mockFetch(200, {
    format: 1,
    items: [],
    counts: { "eval-plans": 0, edd: 0, "state-packs": 0, "eval-builds": 0, "state-items": 2, total: 2 },
    next: null,
  });
  const optInPage = await fetchEvalArtifacts({ includeSections: ["state-items"] });
  const optInUrl = new URL(optInCalls[0] ?? "", "http://localhost");
  expect(optInUrl.searchParams.getAll("include_sections")).toEqual(["state-items"]);
  expect(optInPage.counts["state-items"]).toBe(2);

  mockFetch(200, {
    format: 1,
    items: [],
    counts: { "eval-plans": 1, edd: 0, "state-packs": 0, "eval-builds": 0, total: 1 },
    next: null,
  });
  const legacyPage = await fetchEvalArtifacts({ includeSections: ["state-items"] });
  expect(legacyPage.counts["state-items"]).toBeUndefined();
  expect(legacyPage.counts.total).toBe(1);
});

it("projects a hosted state-pack manifest and tolerates missing pack fields", async () => {
  mockFetch(200, {
    schema_version: 1,
    section: "state-packs",
    id: "pack.v1",
    name: "Pack One",
    description: "Saved pack",
    source: { kind: "state_pack", id: "pack.v1", gym: "shop", work_repo: "example/shop", base_sha: "abc1234" },
    privacy: { tier: "shared", sanitized: true, redacted: true, contains_db_dump: false, excluded_count: 2 },
    revision: ARTIFACT_REV,
    file_count: 4,
    total_bytes: 2048,
    created_at: "2026-12-29T10:00:00Z",
    saved_at: "2026-12-30T09:00:00Z",
    updated_at: "2026-12-30T10:00:00Z",
    gym: "shop",
    project: "checkout",
    save_id: "save-1",
    captured_at: "2026-12-29T09:00:00Z",
    repo: { work_repo: "example/shop", base_ref: "main", base_sha: "abc1234", issue_count: 4 },
    files: {
      "initial_state/board.json": { bytes: 10, sha256: "1".repeat(64) },
      "initial_state/application.dump": { bytes: 20, sha256: "2".repeat(64) },
      "initial_state/prior-job.json": { bytes: 30, sha256: "3".repeat(64) },
      "initial_state/notes.bundle": { bytes: 40, sha256: "4".repeat(64) },
    },
    scenario_files: {
      "scenario/advance.sh": { bytes: 50, sha256: "5".repeat(64), executable: true },
      "scenario/readme.txt": { bytes: 60, sha256: "6".repeat(64), executable: false },
    },
    prod_ready: { ready: false, reasons: ["dump present", 7] },
  });
  const full = statePackOverviewOf(await fetchEvalArtifact("state-packs", "pack.v1"));
  expect(full.privacy).toEqual({
    tier: "shared",
    sanitized: true,
    redacted: true,
    containsDbDump: false,
    excludedCount: 2,
    sanitizedBy: undefined,
  });
  expect(full.readiness).toEqual({ ready: false, reasons: ["dump present"] });
  expect(full).toMatchObject({
    gym: "shop",
    project: "checkout",
    repository: "example/shop",
    baseRef: "main",
    baseSha: "abc1234",
    sourceKind: "state_pack",
    sourceId: "pack.v1",
  });
  expect(full.content).toEqual({
    initialStateFiles: 4,
    scenarioFiles: 2,
    executableScenarios: 1,
    hasDump: true,
    hasPriorJob: true,
    attachmentCount: 1,
    issueCount: 4,
  });

  mockFetch(200, {
    schema_version: 1,
    section: "state-packs",
    id: "pack.v1",
    name: "Pack One",
    description: "",
    source: { note: { nested: true } },
    privacy: { tier: 3, sanitized: "yes", contains_db_dump: 1 },
    revision: ARTIFACT_REV,
    file_count: 0,
    total_bytes: 0,
    created_at: "",
    saved_at: "",
    updated_at: "",
    files: {},
    prod_ready: { reasons: ["no ready flag"] },
  });
  const sparse = statePackOverviewOf(await fetchEvalArtifact("state-packs", "pack.v1"));
  expect(sparse.privacy).toEqual({
    tier: undefined,
    sanitized: undefined,
    redacted: undefined,
    containsDbDump: undefined,
    excludedCount: undefined,
    sanitizedBy: undefined,
  });
  expect(sparse.readiness).toBeUndefined();
  expect(sparse.gym).toBeUndefined();
  expect(sparse.repository).toBeUndefined();
  expect(sparse.content).toMatchObject({
    initialStateFiles: 0,
    scenarioFiles: 0,
    hasDump: false,
    hasPriorJob: false,
    attachmentCount: 0,
    issueCount: undefined,
  });
});

it("surfaces 409 conflict status from saved artifact file previews", async () => {
  mockFetch(409, { detail: "revision_changed" });
  await expect(
    fetchEvalArtifactFile("state-packs", "pack.v1", ARTIFACT_REV, "initial_state/board.json"),
  ).rejects.toMatchObject({ status: 409, message: "revision_changed" });
});

const ARTIFACT_REQUEST_ID = "92869790-1d58-4e0b-aa69-8b696977a42c";
const ARTIFACT_TASK_ID = "cd14d2fa-f954-5a59-9c54-2d8aba279e27";

/** Stub fetch for artifact writes, capturing URL, method, JSON body, content type and signal. */
function captureArtifactFetch(status = 200, body: unknown = {}) {
  const calls: { url: string; method: string; contentType: string | null; rawBody: string | null; signal?: AbortSignal | null }[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const headers = new Headers(init?.headers);
      calls.push({
        url: String(input),
        method: init?.method ?? "GET",
        contentType: headers.get("Content-Type"),
        rawBody: typeof init?.body === "string" ? init.body : null,
        signal: init?.signal,
      });
      return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
    }),
  );
  return calls;
}

it("saves an eval plan while preserving omitted vs explicit null state_pack_id and extra receipt keys", async () => {
  const controller = new AbortController();
  const calls = captureArtifactFetch(200, {
    section: "eval-plans",
    id: "plan_1",
    revision: ARTIFACT_REV,
    extra_flag: true,
  });

  const minimal = await saveEvalPlanArtifact(
    "plan_1",
    { request_id: ARTIFACT_REQUEST_ID, expected_version: 0 },
    controller.signal,
  );
  expect(minimal).toEqual({
    section: "eval-plans",
    id: "plan_1",
    revision: ARTIFACT_REV,
    extra_flag: true,
  });
  expect(calls[0]?.method).toBe("POST");
  expect(calls[0]?.url).toContain("/refinement/eval-artifacts/eval-plans/plan_1/save");
  expect(calls[0]?.contentType).toBe("application/json");
  expect(calls[0]?.signal).toBe(controller.signal);
  const minimalBody = JSON.parse(calls[0]?.rawBody ?? "{}") as Record<string, unknown>;
  expect(minimalBody).toEqual({ request_id: ARTIFACT_REQUEST_ID, expected_version: 0 });
  expect("state_pack_id" in minimalBody).toBe(false);
  expect("artifact_id" in minimalBody).toBe(false);

  await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 2,
    state_pack_id: null,
    artifact_id: null,
    gym_id: null,
    world: null,
    include_scaffold: false,
  });
  const nullBody = JSON.parse(calls[1]?.rawBody ?? "{}") as Record<string, unknown>;
  expect("state_pack_id" in nullBody).toBe(true);
  expect(nullBody).toEqual({
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 2,
    state_pack_id: null,
    artifact_id: null,
    gym_id: null,
    world: null,
    include_scaffold: false,
  });

  await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 3,
    state_pack_id: undefined,
  });
  const undefBody = JSON.parse(calls[2]?.rawBody ?? "{}") as Record<string, unknown>;
  expect("state_pack_id" in undefBody).toBe(false);

  await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 4,
    artifact_id: "plan.v2",
    gym_id: "shop",
    world: "invented",
    state_pack_id: "pack.v1",
    include_scaffold: true,
  });
  expect(JSON.parse(calls[3]?.rawBody ?? "{}")).toEqual({
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 4,
    artifact_id: "plan.v2",
    gym_id: "shop",
    world: "invented",
    state_pack_id: "pack.v1",
    include_scaffold: true,
  });
});

it("saves an eval build artifact and passes through extra receipt keys", async () => {
  const controller = new AbortController();
  const calls = captureArtifactFetch(200, {
    section: "eval-builds",
    id: ARTIFACT_TASK_ID,
    revision: ARTIFACT_REV,
    copied: 3,
  });

  const receipt = await saveEvalBuildArtifact(
    ARTIFACT_TASK_ID,
    { request_id: ARTIFACT_REQUEST_ID },
    controller.signal,
  );
  expect(receipt).toEqual({
    section: "eval-builds",
    id: ARTIFACT_TASK_ID,
    revision: ARTIFACT_REV,
    copied: 3,
  });
  expect(calls).toHaveLength(1);
  expect(calls[0]?.method).toBe("POST");
  expect(calls[0]?.url).toContain(`/refinement/eval-artifacts/eval-builds/${ARTIFACT_TASK_ID}/save`);
  expect(calls[0]?.signal).toBe(controller.signal);
  expect(JSON.parse(calls[0]?.rawBody ?? "{}")).toEqual({ request_id: ARTIFACT_REQUEST_ID });
});

it.each([
  ["eval-plans", "plan_1", { section: "eval-plans", id: "plan_1", revision: ARTIFACT_REV }],
  ["edd", "edd-1", { section: "edd", id: "edd-1", revision: ARTIFACT_REV, blobs_removed: 0, freed_bytes: 0 }],
  [
    "state-packs",
    "pack.v1",
    { section: "state-packs", id: "pack.v1", revision: ARTIFACT_REV, blobs_removed: 2, freed_bytes: 128, note: "kept" },
  ],
  ["eval-builds", ARTIFACT_TASK_ID, { section: "eval-builds", id: ARTIFACT_TASK_ID, revision: ARTIFACT_REV }],
] as const)("deletes an artifact in %s with confirmed revision and passes through receipt keys", async (section, id, reply) => {
  const controller = new AbortController();
  const calls = captureArtifactFetch(200, reply);

  const receipt = await deleteEvalArtifact(
    section,
    id,
    { request_id: ARTIFACT_REQUEST_ID, confirm: true, expected_version: ARTIFACT_REV },
    controller.signal,
  );
  expect(receipt).toEqual(reply);
  expect(calls).toHaveLength(1);
  expect(calls[0]?.method).toBe("POST");
  expect(calls[0]?.url).toContain(`/refinement/eval-artifacts/${section}/${id}/delete`);
  expect(calls[0]?.signal).toBe(controller.signal);
  expect(JSON.parse(calls[0]?.rawBody ?? "{}")).toEqual({
    request_id: ARTIFACT_REQUEST_ID,
    confirm: true,
    expected_version: ARTIFACT_REV,
  });
});

it("rejects invalid eval artifact paths, aliases, coercion and extra fields before fetch", async () => {
  const calls = captureArtifactFetch(200, {});
  const validPlan = { request_id: ARTIFACT_REQUEST_ID, expected_version: 0 };
  const validDelete = { request_id: ARTIFACT_REQUEST_ID, confirm: true as const, expected_version: ARTIFACT_REV };

  for (const planId of ["", "bad.name", "Upper", "-lead", "_lead", "a/b"]) {
    await expect(saveEvalPlanArtifact(planId, validPlan)).rejects.toThrow();
  }
  for (const body of [
    { request_id: "bad", expected_version: 0 },
    { request_id: ARTIFACT_REQUEST_ID, expected_version: -1 },
    { request_id: ARTIFACT_REQUEST_ID, expected_version: 1.5 },
    { request_id: ARTIFACT_REQUEST_ID, expected_version: true },
    { ...validPlan, world: "unknown" },
    { ...validPlan, include_scaffold: "false" },
    { ...validPlan, state_pack: "pack.v1" },
    { ...validPlan, owner: "someone" },
  ]) {
    await expect(saveEvalPlanArtifact("plan_1", body as never)).rejects.toThrow();
  }

  await expect(saveEvalBuildArtifact("not-a-uuid", { request_id: ARTIFACT_REQUEST_ID })).rejects.toThrow();
  await expect(saveEvalBuildArtifact(ARTIFACT_TASK_ID, { request_id: "bad" })).rejects.toThrow();
  await expect(
    saveEvalBuildArtifact(ARTIFACT_TASK_ID, { request_id: ARTIFACT_REQUEST_ID, owner: "someone" } as never),
  ).rejects.toThrow();

  await expect(deleteEvalArtifact("other" as EvalArtifactSection, "pack.v1", validDelete)).rejects.toThrow();
  for (const id of ["", "_bad", ".bad", "Bad", "a/b"]) {
    await expect(deleteEvalArtifact("state-packs", id, validDelete)).rejects.toThrow();
  }
  for (const body of [
    { ...validDelete, request_id: "bad" },
    { ...validDelete, confirm: false },
    { ...validDelete, confirm: 1 },
    { ...validDelete, confirm: "true" },
    { ...validDelete, expected_version: ARTIFACT_REV.toUpperCase() },
    { ...validDelete, expected_version: "abc" },
    { request_id: ARTIFACT_REQUEST_ID, confirm: true, revision: ARTIFACT_REV },
    { ...validDelete, owner: "someone" },
  ]) {
    await expect(deleteEvalArtifact("state-packs", "pack.v1", body as never)).rejects.toThrow();
  }

  expect(calls).toHaveLength(0);
});

it("saves an EDD board with the selected scaffold options and returns the saved copy", async () => {
  const { signal } = new AbortController();
  const request = { request_id: ARTIFACT_REQUEST_ID };
  const receipt = { section: "edd", id: "copy.v2", revision: ARTIFACT_REV, extra_flag: true };
  const calls = captureArtifactFetch(200, receipt);
  for (const body of [
    request,
    { ...request, artifact_id: "copy.v2", include_scaffold: false, port_base: null },
    { ...request, artifact_id: null, port_base: 1024 },
    { ...request, port_base: 64500 },
  ]) {
    await expect(saveEddArtifact("board_1-a", body, signal)).resolves.toEqual(receipt);
    const call = calls.at(-1);
    expect(call).toMatchObject({
      url: "/api/ge/refinement/eval-artifacts/edd/board_1-a/save",
      method: "POST",
      contentType: "application/json",
    });
    expect(call?.signal).toBe(signal);
    expect(JSON.parse(call?.rawBody ?? "{}")).toEqual(body);
  }
});

it("rejects invalid EDD save addresses and fields before calling the API", async () => {
  const calls = captureArtifactFetch();
  const request = { request_id: ARTIFACT_REQUEST_ID };
  for (const id of ["bad.name", "Upper", "-lead", "a#tag", "a/b"]) {
    await expect(saveEddArtifact(id, request)).rejects.toThrow(/board id/);
  }
  await expect(saveEddArtifact(null as never, request)).rejects.toThrow();
  for (const body of [
    { request_id: "bad" },
    { ...request, owner: "other" },
    { ...request, artifact_id: 42 },
    { ...request, include_scaffold: "false" },
    ...[1023, 64501, 1024.5, "1024"].map((port_base) => ({ ...request, port_base })),
  ]) {
    await expect(saveEddArtifact("board_1-a", body as never)).rejects.toThrow();
  }
  expect(calls).toHaveLength(0);
});

it("rejects a different section or an incomplete EDD save receipt", async () => {
  for (const receipt of [
    { section: "eval-plans", id: "copy", revision: ARTIFACT_REV },
    { section: "edd", id: "copy" },
    { section: "edd", revision: ARTIFACT_REV },
  ]) {
    captureArtifactFetch(200, receipt);
    await expect(saveEddArtifact("board_1-a", { request_id: ARTIFACT_REQUEST_ID }))
      .rejects.toMatchObject({ status: 200, message: expect.stringContaining("request_id") });
  }
});

it("reports an unreadable plan save receipt with its HTTP status", async () => {
  captureArtifactFetch(200, { section: "eval-builds", id: "plan_1", revision: ARTIFACT_REV });
  await expect(
    saveEvalPlanArtifact("plan_1", { request_id: ARTIFACT_REQUEST_ID, expected_version: 0 }),
  ).rejects.toMatchObject({ name: "DatasetRequestError", status: 200, message: expect.stringContaining("request_id") });
});

it("reports an unreadable build save receipt with its HTTP status", async () => {
  captureArtifactFetch(200, { section: "eval-plans", id: ARTIFACT_TASK_ID, revision: ARTIFACT_REV });
  await expect(
    saveEvalBuildArtifact(ARTIFACT_TASK_ID, { request_id: ARTIFACT_REQUEST_ID }),
  ).rejects.toMatchObject({ name: "DatasetRequestError", status: 200, message: expect.stringContaining("request_id") });
});

it("reports an unreadable delete receipt with its HTTP status", async () => {
  captureArtifactFetch(202, {
    section: "state-packs",
    id: "pack.v1",
    revision: ARTIFACT_REV,
    blobs_removed: -1,
  });
  await expect(
    deleteEvalArtifact("state-packs", "pack.v1", {
      request_id: ARTIFACT_REQUEST_ID,
      confirm: true,
      expected_version: ARTIFACT_REV,
    }),
  ).rejects.toMatchObject({ name: "DatasetRequestError", status: 202, message: expect.stringContaining("request_id") });
});

it.each(["", "{"])("throws DatasetRequestError on unreadable 200 receipt %j", async (raw) => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(raw, { status: 200 })));
  const caught = await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 0,
  }).catch((error: unknown) => error);
  expect(caught).toBeInstanceOf(DatasetRequestError);
  expect(caught).not.toBeInstanceOf(EvalArtifactConflictError);
  expect(caught).toMatchObject({ status: 200 });
  expect((caught as Error).message).toContain("request_id");
});

it.each([200, 409])("preserves cancellation while reading an artifact response with status %i", async (status) => {
  const aborted = new DOMException("Cancelled while reading the body", "AbortError");
  const response = new Response(null, { status });
  vi.spyOn(response, "json").mockRejectedValueOnce(aborted);
  vi.stubGlobal("fetch", vi.fn(async () => response));

  await expect(saveEvalBuildArtifact(ARTIFACT_TASK_ID, { request_id: ARTIFACT_REQUEST_ID }))
    .rejects.toBe(aborted);
});

it("saves an eval build with UUIDs that use a non-RFC variant", async () => {
  const taskId = "cd14d2fa-f954-5a59-7c54-2d8aba279e27";
  const requestId = "92869790-1d58-4e0b-7a69-8b696977a42c";
  const calls = captureArtifactFetch(200, { section: "eval-builds", id: taskId, revision: ARTIFACT_REV });

  await expect(saveEvalBuildArtifact(taskId, { request_id: requestId }))
    .resolves.toMatchObject({ section: "eval-builds", id: taskId, revision: ARTIFACT_REV });
  expect(calls[0]?.url).toBe(`/api/ge/refinement/eval-artifacts/eval-builds/${taskId}/save`);
  expect(calls[0]?.rawBody).toBe(JSON.stringify({ request_id: requestId }));
});

it.each([-1, "7"])("preserves a 409 summary when the draft version %j cannot be reused", async (version) => {
  captureArtifactFetch(409, { detail: { error: "newer_version", summary: "Reload the draft.", version } });

  const caught = await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 1,
  }).catch((error: unknown) => error);
  expect(caught).toBeInstanceOf(DatasetRequestError);
  expect(caught).not.toBeInstanceOf(EvalArtifactConflictError);
  expect(caught).toMatchObject({ status: 409, message: "Reload the draft." });
});

it("throws EvalArtifactConflictError for structured 409 newer_version and DatasetRequestError otherwise", async () => {
  const conflict = { error: "newer_version" as const, summary: "Reload the draft.", version: 7 };
  captureArtifactFetch(409, { detail: conflict });

  const caught = await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 1,
  }).catch((error: unknown) => error);
  expect(caught).toBeInstanceOf(EvalArtifactConflictError);
  expect(caught).toBeInstanceOf(DatasetRequestError);
  expect(caught).toMatchObject({
    name: "EvalArtifactConflictError",
    status: 409,
    message: "Reload the draft.",
    conflict,
  });

  // Malformed newer_version stays a plain DatasetRequestError.
  captureArtifactFetch(409, { detail: { error: "newer_version", version: "7" } });
  const malformed = await saveEvalPlanArtifact("plan_1", {
    request_id: ARTIFACT_REQUEST_ID,
    expected_version: 1,
  }).catch((error: unknown) => error);
  expect(malformed).toBeInstanceOf(DatasetRequestError);
  expect(malformed).not.toBeInstanceOf(EvalArtifactConflictError);
  expect(malformed).toMatchObject({ status: 409 });

  for (const code of ["request_conflict", "artifact_unavailable", "artifact_in_use", "revision_changed"]) {
    captureArtifactFetch(409, { detail: code });
    const err = await deleteEvalArtifact("state-packs", "pack.v1", {
      request_id: ARTIFACT_REQUEST_ID,
      confirm: true,
      expected_version: ARTIFACT_REV,
    }).catch((error: unknown) => error);
    expect(err).toBeInstanceOf(DatasetRequestError);
    expect(err).not.toBeInstanceOf(EvalArtifactConflictError);
    expect(err).toMatchObject({ status: 409, message: code });
    await expect(saveEddArtifact("board_1-a", { request_id: ARTIFACT_REQUEST_ID }))
      .rejects.toMatchObject({ status: 409, message: code });
  }

  for (const [status, detail, expected] of [
    [401, "Sign-in required", "Sign-in required"],
    [403, "A signed-in browser session is required", "A signed-in browser session is required"],
    [404, "Eval artifact not found", "Eval artifact not found"],
    [422, [{ msg: "bad input" }], "Dataset request failed with HTTP 422"],
    [503, "Refinement is unavailable. Try again later.", "Refinement is unavailable. Try again later."],
  ] as const) {
    captureArtifactFetch(status, { detail });
    const err = await saveEvalBuildArtifact(ARTIFACT_TASK_ID, {
      request_id: ARTIFACT_REQUEST_ID,
    }).catch((error: unknown) => error);
    expect(err).toBeInstanceOf(DatasetRequestError);
    expect(err).not.toBeInstanceOf(EvalArtifactConflictError);
    expect(err).toMatchObject({ status, message: expected });
    await expect(saveEddArtifact("board_1-a", { request_id: ARTIFACT_REQUEST_ID }))
      .rejects.toMatchObject({ status, message: expected });
  }
});
