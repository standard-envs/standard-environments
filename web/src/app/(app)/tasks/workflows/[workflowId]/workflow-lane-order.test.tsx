import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as pluginHooks from "@/data/plugin-cards-hooks";
import * as plugins from "@/data/plugin-settings-client";
import { recordsOf, type RefinementLaneOrdering, type WorkflowRecords } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowLane, WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import {
  matchesLaneOrdering,
  orderWorkflowLanes,
  parseExactInstant,
  sameInstant,
} from "./workflow-lane-order";
import { WorkflowPageView } from "./workflow-page";

/** Mock Zero hooks to avoid live sync connections during level-2 ordering tests. */
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginPicks: () => undefined,
  useZeroPluginCards: () => undefined,
}));

const OWNER = identityStore.PRESETS.contributor.userId;
const SHARED = "shared-viewer-1";
const SHOP = "shop";

/** Owner switch and group actions matching the records-v1 lane contract. */
function ownerActions() {
  return [
    { id: "switch", label: "On", enabled: true, why_not: null, input: [{ name: "on", type: "boolean", choices: null, required: true }] },
    { id: "group", label: "Grouping", enabled: true, why_not: null, input: [{ name: "group", type: "choice", choices: ["on", "review", "off"], required: true }] },
  ];
}

/** One workflow record matching the records-v1 detail shape. */
function workflowDoc(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    name: id,
    status: "working",
    own: true,
    problem: null,
    lanes: 6,
    lanes_on: 0,
    runs: 5,
    open: 0,
    master_due: false,
    hide_off: false,
    group: null,
    actions: [],
    ...over,
  };
}

/** One hosted lane record matching the records-v1 detail shape. */
function laneDoc(workflow: string, name: string, over: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    workflow,
    name,
    on: false,
    grouping: "off",
    status: "off",
    runs: 1,
    open: 0,
    next_run: null,
    latest: null,
    overrides: [],
    actions: ownerActions(),
    ...over,
  };
}

/** One app run row for level-2 lane ordering cases. */
function makeRun(workflowId: string, laneName: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: "00000000-0000-4000-8000-000000000001",
    workflow_id: workflowId,
    lane: laneName,
    folder: "r-default",
    name: "Display name",
    source_url: null,
    started_at: "2026-12-20T08:00:00Z",
    last_event_at: "2026-12-20T08:00:00Z",
    ended_at: "2026-12-20T08:00:00Z",
    session_count: 1,
    step_count: 2,
    total_tokens: 100,
    estimated_cost_usd: null,
    ...over,
  };
}

/** One app lane summary row as returned by `GET /workflows/{id}/lanes`. */
function makeLane(
  workflowId: string,
  name: string,
  newest: Partial<WorkflowRun>,
  runs = 1,
  hasOpenRun = newest.ended_at === null,
): WorkflowLane {
  return { name, runs, newest: makeRun(workflowId, name, newest), has_open_run: hasOpenRun };
}

/** Return the rendered lane names from level-2 `<li aria-label="... lane">` items in DOM order. */
function renderedLaneOrder(): string[] {
  return screen
    .getAllByRole("listitem")
    .map((item) => item.getAttribute("aria-label") ?? "")
    .filter((label) => label.endsWith(" lane"))
    .map((label) => label.slice(0, -" lane".length));
}

/** Build a `WorkflowRecords` value from synthetic lane ordering definitions for pure helper tests. */
function recordsWith(
  workflowId: string,
  lanes: readonly { readonly name: string; readonly ordering: RefinementLaneOrdering | null }[],
): WorkflowRecords {
  return {
    workflow: {
      status: "working",
      problem: null,
      lanes: lanes.length,
      lanesOn: lanes.length,
      runs: lanes.length,
      open: 0,
      hideOff: false,
      masterDue: false,
      active: null,
      review: null,
      group: null,
      masterNow: null,
      replan: null,
    },
    lanes: lanes.map(({ name, ordering }) => ({
      name,
      on: true,
      grouping: "off",
      overrides: [],
      ordering,
      status: "done",
      runs: ordering?.run ? 1 : 0,
      open: 0,
      nextRun: null,
      switchAction: null,
      groupAction: null,
    })),
    runs: [],
    rounds: [],
    tracker: [],
  };
}

/** The 6-lane records-v1 ordering detail payload for workflow `shop`. */
function mixedOrderingDetail(shared = false, overWorkflow: Record<string, unknown> = {}) {
  const actions = shared ? [] : ownerActions();
  return {
    format: 1,
    workflows: [workflowDoc(SHOP, { own: !shared, ...overWorkflow })],
    lanes: [
      laneDoc(SHOP, "order_claimed_step_newer", {
        latest: "2026-12-22T14:00:00+00:00",
        actions,
        ordering: {
          run: "r-claimed",
          run_id: "00000000-0000-4000-8000-000000000002",
          saved_at: "2026-12-20T08:00:00.000000+00:00",
          activity_ms: 1797948000000,
        },
      }),
      laneDoc(SHOP, "order_no_runs", {
        runs: 0,
        latest: null,
        actions,
        ordering: { run: null, run_id: null, saved_at: null, activity_ms: 0 },
      }),
      laneDoc(SHOP, "order_queued_at_only", {
        latest: "2026-12-20T11:00:00.000000+00:00",
        actions,
        ordering: {
          run: "r-qplan",
          run_id: "00000000-0000-4000-8000-000000000004",
          saved_at: "2026-12-20T11:00:00.000000+00:00",
          activity_ms: 1797764400000,
        },
      }),
      laneDoc(SHOP, "order_queued_build_fallback", {
        latest: "2026-12-22T12:00:00+00:00",
        actions,
        ordering: {
          run: "r-qbuild",
          run_id: "00000000-0000-4000-8000-000000000005",
          saved_at: "2026-12-20T09:00:00.000000+00:00",
          activity_ms: 1797757200000,
        },
      }),
      laneDoc(SHOP, "order_run_newer", {
        open: 1,
        latest: "2026-12-21T12:00:00.123789+00:00",
        actions,
        ordering: {
          run: "r-plain",
          run_id: "00000000-0000-4000-8000-000000000003",
          saved_at: "2026-12-21T12:00:00.123789+00:00",
          activity_ms: 1797854400123,
        },
      }),
      laneDoc(SHOP, "order_step_newer", {
        latest: "2026-12-22T15:00:00+00:00",
        actions,
        ordering: {
          run: "r-step",
          run_id: "00000000-0000-4000-8000-000000000001",
          saved_at: "2026-12-20T10:00:00.123456+00:00",
          activity_ms: 1797951600000,
        },
      }),
    ],
    runs: [],
    rounds: [],
    tracker: [],
  };
}

/** Matching 5 app lanes in app API order (by newest run ended_at descending). */
function mixedAppLanes(): WorkflowLane[] {
  return [
    makeLane(SHOP, "order_run_newer", {
      run_id: "00000000-0000-4000-8000-000000000003",
      folder: "r-plain",
      name: "Plain run",
      started_at: "2026-12-21T12:00:00.123789Z",
      last_event_at: "2026-12-21T12:00:00.123789Z",
      ended_at: "2026-12-21T12:00:00.123789Z",
    }),
    makeLane(SHOP, "order_queued_at_only", {
      run_id: "00000000-0000-4000-8000-000000000004",
      folder: "r-qplan",
      name: "Queued plan",
      started_at: "2026-12-20T11:00:00Z",
      last_event_at: "2026-12-20T11:00:00Z",
      ended_at: "2026-12-20T11:00:00Z",
    }),
    makeLane(SHOP, "order_step_newer", {
      run_id: "00000000-0000-4000-8000-000000000001",
      folder: "r-step",
      name: "Step newer",
      started_at: "2026-12-20T10:00:00.123456Z",
      last_event_at: "2026-12-20T10:00:00.123456Z",
      ended_at: "2026-12-20T10:00:00.123456Z",
    }),
    makeLane(SHOP, "order_queued_build_fallback", {
      run_id: "00000000-0000-4000-8000-000000000005",
      folder: "r-qbuild",
      name: "Queued build",
      started_at: "2026-12-20T09:00:00Z",
      last_event_at: "2026-12-20T09:00:00Z",
      ended_at: "2026-12-20T09:00:00Z",
    }),
    makeLane(SHOP, "order_claimed_step_newer", {
      run_id: "00000000-0000-4000-8000-000000000002",
      folder: "r-claimed",
      name: "Claimed step",
      started_at: "2026-12-20T08:00:00Z",
      last_event_at: "2026-12-20T08:00:00Z",
      ended_at: "2026-12-20T08:00:00Z",
    }),
  ];
}

/** Stub `/refinement/` fetch routes and record every requested path. */
function stubRefinement(initial: { status?: number; body: unknown }) {
  const state = { answer: initial, calls: [] as string[] };
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
      state.calls.push(path);
      if (path.endsWith("/refinements")) {
        return new Response(
          JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }),
          { status: 200 },
        );
      }
      if (path.includes("/staged-settings")) {
        return new Response(JSON.stringify({ settings: [] }), { status: 200 });
      }
      if (path.includes("/settings")) {
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }), { status: 200 });
      }
      if (path.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: null }), { status: 200 });
      }
      if (path.includes("/credentials")) {
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }), { status: 200 });
      }
      return new Response(JSON.stringify(state.answer.body), { status: state.answer.status ?? 200 });
    }),
  );
  return state;
}

/** Stub folder and lane queries for `workflowId`. */
function stubApp(workflowId: string, lanes: WorkflowLane[], owner = OWNER, setUp = true) {
  const folder = { folder_id: workflowId, owner_id: owner, name: "Shop", created_at: "2026-12-20T00:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
  return {
    folder: vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
      ...folder,
      groups: [],
      refinement: setUp ? { repository: null } : null,
    }),
    lanes: vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue(lanes),
    runs: vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]),
  };
}

/** Mount `WorkflowPageView` inside a live-events provider. */
function mountWorkflow(workflowId: string, client?: QueryClient) {
  const { Wrapper } = liveWrapper(client);
  return render(<WorkflowPageView workflowId={workflowId} />, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(pluginHooks, "useFollowPlugins").mockImplementation(() => {});
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "workflow-refinement",
    version: "1",
    targets: [],
    refusal: null,
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("normalizes UTC offsets and trailing zeros without collapsing sub-millisecond instants", () => {
  expect(sameInstant("2026-12-21T10:00:00Z", "2026-12-21T10:00:00.000000+00:00")).toBe(true);
  expect(sameInstant("2026-12-21T10:00:00.123001Z", "2026-12-21T10:00:00.123001+00:00")).toBe(true);
  expect(sameInstant("2026-12-21T12:00:00.123001+02:00", "2026-12-21T10:00:00.123001+00:00")).toBe(true);
  expect(sameInstant("2026-12-21T05:00:00.123001-05:00", "2026-12-21T10:00:00.123001+00:00")).toBe(true);
  expect(sameInstant("2026-12-21T10:00:00.123000Z", "2026-12-21T10:00:00.123+00:00")).toBe(true);

  // Sub-millisecond digits sharing the same JS Date.parse millisecond stay distinct.
  expect(Date.parse("2026-12-21T10:00:00.123001Z")).toBe(Date.parse("2026-12-21T10:00:00.123999+00:00"));
  expect(sameInstant("2026-12-21T10:00:00.123001Z", "2026-12-21T10:00:00.123999+00:00")).toBe(false);

  // Naive, invalid calendar dates and out-of-range offsets are rejected.
  for (const invalid of [
    "2026-12-21T10:00:00",
    "2026-02-30T10:00:00Z",
    "2026-12-21T25:00:00Z",
    "2026-12-21T10:00:00+25:00",
    "not-a-timestamp",
  ]) {
    expect(parseExactInstant(invalid)).toBeNull();
    expect(sameInstant(invalid, invalid)).toBe(false);
  }
});

it("enforces exact workflow, lane, ended run folder, run_id, and save instant matching", () => {
  const baseLane = makeLane(SHOP, "web", {
    run_id: "11111111-aaaa-4bbb-8ccc-111111111111",
    folder: "f-real",
    name: "Display name",
    started_at: "2026-12-21T09:50:00.000000Z",
    last_event_at: "2026-12-21T10:00:00.123001Z",
    ended_at: "2026-12-21T12:00:00.123001+02:00",
  });
  const matched: RefinementLaneOrdering = {
    run: "f-real",
    runId: "11111111-AAAA-4BBB-8CCC-111111111111",
    savedAt: "2026-12-21T10:00:00.123001+00:00",
    activityMs: 1797951600000,
  };

  expect(matchesLaneOrdering(SHOP, baseLane, matched)).toBe(true);
  expect(matchesLaneOrdering("other-wf", baseLane, matched)).toBe(false);
  expect(matchesLaneOrdering(SHOP, { ...baseLane, newest: { ...baseLane.newest, lane: "other" } }, matched)).toBe(false);
  expect(matchesLaneOrdering(SHOP, { ...baseLane, newest: { ...baseLane.newest, ended_at: null } }, matched)).toBe(false);
  expect(matchesLaneOrdering(SHOP, baseLane, null)).toBe(false);
  expect(matchesLaneOrdering(SHOP, baseLane, { ...matched, run: null })).toBe(false);
  expect(matchesLaneOrdering(SHOP, baseLane, { ...matched, runId: null })).toBe(false);
  expect(matchesLaneOrdering(SHOP, baseLane, { ...matched, savedAt: null })).toBe(false);
  // Display name matching ordering.run must never substitute for folder identity.
  expect(
    matchesLaneOrdering(
      SHOP,
      { ...baseLane, newest: { ...baseLane.newest, folder: "f-other", name: "f-real" } },
      matched,
    ),
  ).toBe(false);
  // Microsecond drift on the same UUID and folder must reject.
  expect(matchesLaneOrdering(SHOP, baseLane, { ...matched, savedAt: "2026-12-21T10:00:00.123999+00:00" })).toBe(false);
  // Matching started_at while ended_at differs must reject.
  expect(matchesLaneOrdering(SHOP, baseLane, { ...matched, savedAt: "2026-12-21T09:50:00.000000+00:00" })).toBe(false);

  // UUID workflow_id matches across uppercase/lowercase, while non-UUID workflow, run_id, lane, and folder stay exact.
  const uuidWf = "f0000000-0000-4000-8000-000000000010";
  const uuidLane = makeLane(uuidWf, "web", {
    run_id: "11111111-aaaa-4bbb-8ccc-111111111111",
    folder: "f-real",
    ended_at: "2026-12-21T10:00:00.123001Z",
  });
  expect(matchesLaneOrdering(uuidWf.toUpperCase(), uuidLane, matched)).toBe(true);
  expect(matchesLaneOrdering("Shop", baseLane, matched)).toBe(false);
  expect(
    matchesLaneOrdering(
      SHOP,
      { ...baseLane, newest: { ...baseLane.newest, run_id: "run-non-uuid" } },
      { ...matched, runId: "RUN-NON-UUID" },
    ),
  ).toBe(false);
  expect(
    matchesLaneOrdering(
      SHOP,
      { ...baseLane, newest: { ...baseLane.newest, folder: "F-Real" } },
      matched,
    ),
  ).toBe(false);
});

it("keeps a strict total order across mixed ties and never mutates input arrays", () => {
  const tieMs = Date.parse("2026-12-21T10:00:00Z");
  const appLanes: WorkflowLane[] = [
    makeLane(SHOP, "hosted-b", {
      run_id: "00000000-0000-4000-8000-000000000011",
      folder: "r-b",
      last_event_at: "2026-12-21T10:00:00Z",
      ended_at: "2026-12-21T10:00:00Z",
    }),
    makeLane(SHOP, "app-open", {
      run_id: "00000000-0000-4000-8000-000000000012",
      folder: "r-open",
      last_event_at: "2026-12-21T10:00:00.999Z",
      ended_at: null,
    }),
    makeLane(SHOP, "hosted-a", {
      run_id: "00000000-0000-4000-8000-000000000013",
      folder: "r-a",
      last_event_at: "2026-12-21T10:00:00Z",
      ended_at: "2026-12-21T10:00:00Z",
    }),
    makeLane(SHOP, "app-tie-1", {
      run_id: "00000000-0000-4000-8000-000000000014",
      folder: "r-t1",
      last_event_at: "2026-12-21T10:00:00.000999Z",
      ended_at: null,
    }),
    makeLane(SHOP, "app-tie-2", {
      run_id: "00000000-0000-4000-8000-000000000015",
      folder: "r-t2",
      last_event_at: "2026-12-21T10:00:00.000001Z",
      ended_at: null,
    }),
  ];
  const records = recordsWith(SHOP, [
    {
      name: "hosted-a",
      ordering: { run: "r-a", runId: "00000000-0000-4000-8000-000000000013", savedAt: "2026-12-21T10:00:00.000000+00:00", activityMs: tieMs },
    },
    {
      name: "service-only-active",
      ordering: { run: "r-svc", runId: "00000000-0000-4000-8000-000000000016", savedAt: "2026-12-21T10:00:00.000000+00:00", activityMs: tieMs },
    },
    {
      name: "hosted-b",
      ordering: { run: "r-b", runId: "00000000-0000-4000-8000-000000000011", savedAt: "2026-12-21T10:00:00.000000+00:00", activityMs: tieMs },
    },
    { name: "service-only-legacy", ordering: null },
  ]);

  const snapshotApp = appLanes.map((lane) => lane.name);
  const snapshotSvc = records.lanes.map((lane) => lane.name);
  const ordered = orderWorkflowLanes(SHOP, appLanes, records);

  expect(ordered.map((entry) => entry.name)).toEqual([
    "app-open",
    "app-tie-1",
    "app-tie-2",
    "hosted-a",
    "service-only-active",
    "hosted-b",
    "service-only-legacy",
  ]);
  expect(appLanes.map((lane) => lane.name)).toEqual(snapshotApp);
  expect(records.lanes.map((lane) => lane.name)).toEqual(snapshotSvc);
});

it("orders matched hosted lanes and service-only empty lane by ordering.activity_ms with zero run reads", async () => {
  const consoleErr = vi.spyOn(console, "error").mockImplementation(() => {});
  const appLanes = mixedAppLanes();
  const originalOrder = appLanes.map((lane) => lane.name);
  const spies = stubApp(SHOP, appLanes, OWNER);
  const svc = stubRefinement({ status: 200, body: mixedOrderingDetail(false) });

  mountWorkflow(SHOP);

  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual([
      "order_step_newer",
      "order_claimed_step_newer",
      "order_run_newer",
      "order_queued_at_only",
      "order_queued_build_fallback",
      "order_no_runs",
    ]);
  });

  expect(appLanes.map((lane) => lane.name)).toEqual(originalOrder);
  expect(spies.runs).not.toHaveBeenCalled();
  expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
  expect(svc.calls.filter((path) => path === `/refinement/workflows/${SHOP}`)).toHaveLength(1);
  expect(consoleErr).not.toHaveBeenCalled();
});

it("renders the same hosted lane order for a shared read-only viewer without owner controls", async () => {
  const consoleErr = vi.spyOn(console, "error").mockImplementation(() => {});
  const spies = stubApp(SHOP, mixedAppLanes(), SHARED);
  stubRefinement({ status: 200, body: mixedOrderingDetail(true) });

  mountWorkflow(SHOP);

  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual([
      "order_step_newer",
      "order_claimed_step_newer",
      "order_run_newer",
      "order_queued_at_only",
      "order_queued_build_fallback",
      "order_no_runs",
    ]);
  });

  const firstRow = screen.getByRole("listitem", { name: "order_step_newer lane" });
  expect(within(firstRow).queryByRole("combobox")).toBeNull();
  expect(within(firstRow).queryByRole("checkbox")).toBeNull();
  expect(within(firstRow).queryByRole("link", { name: /settings/i })).toBeNull();
  expect(screen.queryByRole("checkbox", { name: /Hide the lanes that are off/i })).toBeNull();
  expect(spies.runs).not.toHaveBeenCalled();
  expect(consoleErr).not.toHaveBeenCalled();
});

it("preserves service input order for both tie permutations even when app API sorts alphabetically", async () => {
  const tieMs = Date.parse("2026-12-21T10:00:00Z");
  const appTies = [
    makeLane(SHOP, "order_tied_a", {
      run_id: "00000000-0000-4000-8000-000000000021",
      folder: "r-a",
      started_at: "2026-12-21T09:00:00Z",
      last_event_at: "2026-12-21T09:00:00Z",
      ended_at: "2026-12-21T09:00:00Z",
    }),
    makeLane(SHOP, "order_tied_b", {
      run_id: "00000000-0000-4000-8000-000000000022",
      folder: "r-b",
      started_at: "2026-12-21T09:00:00Z",
      last_event_at: "2026-12-21T09:00:00Z",
      ended_at: "2026-12-21T09:00:00Z",
    }),
  ];
  const laneA = laneDoc(SHOP, "order_tied_a", {
    on: true,
    status: "done",
    ordering: {
      run: "r-a",
      run_id: "00000000-0000-4000-8000-000000000021",
      saved_at: "2026-12-21T09:00:00.000000+00:00",
      activity_ms: tieMs,
    },
  });
  const laneB = laneDoc(SHOP, "order_tied_b", {
    on: true,
    status: "done",
    ordering: {
      run: "r-b",
      run_id: "00000000-0000-4000-8000-000000000022",
      saved_at: "2026-12-21T09:00:00.000000+00:00",
      activity_ms: tieMs,
    },
  });

  stubApp(SHOP, appTies, OWNER);
  stubRefinement({ status: 200, body: { format: 1, workflows: [workflowDoc(SHOP)], lanes: [laneA, laneB], runs: [], rounds: [] } });
  const viewAb = mountWorkflow(SHOP);
  await waitFor(() => expect(renderedLaneOrder()).toEqual(["order_tied_a", "order_tied_b"]));
  viewAb.unmount();

  stubApp(SHOP, appTies, OWNER);
  stubRefinement({ status: 200, body: { format: 1, workflows: [workflowDoc(SHOP)], lanes: [laneB, laneA], runs: [], rounds: [] } });
  mountWorkflow(SHOP);
  await waitFor(() => expect(renderedLaneOrder()).toEqual(["order_tied_b", "order_tied_a"]));
});

it("matches five-lane parity order with slash, space, percent, active newest-run exception, and Hide Off older open run", async () => {
  const wf = "f0000000-0000-4000-8000-000000000010";
  // App API order puts a b and evals-prod ahead of control/plane (because build finished at 16:00Z).
  const appLanes = [
    makeLane(
      wf,
      "control-plane",
      {
        run_id: "00000000-0000-4000-8000-000000000101",
        folder: "cp-running",
        name: "cp-running",
        started_at: "2026-12-26T18:00:00Z",
        last_event_at: "2026-12-26T18:10:00Z",
        ended_at: null,
      },
      2,
      true,
    ),
    makeLane(wf, "a b", {
      run_id: "00000000-0000-4000-8000-000000000104",
      folder: "space-finished",
      name: "space-finished",
      started_at: "2026-12-25T13:00:00Z",
      last_event_at: "2026-12-25T13:20:00Z",
      ended_at: "2026-12-25T13:20:00Z",
    }),
    makeLane(
      wf,
      "evals-prod",
      {
        run_id: "00000000-0000-4000-8000-000000000103",
        folder: "ep-newer-queued-build",
        name: "ep-newer-queued-build",
        started_at: "2026-12-25T12:00:00Z",
        last_event_at: "2026-12-25T12:10:00Z",
        ended_at: "2026-12-25T12:10:00Z",
      },
      2,
      true,
    ),
    makeLane(wf, "control/plane", {
      run_id: "00000000-0000-4000-8000-000000000102",
      folder: "slash-finished-pr",
      name: "slash-finished-pr",
      started_at: "2026-12-25T11:30:00Z",
      last_event_at: "2026-12-25T11:40:00Z",
      ended_at: "2026-12-25T11:40:00Z",
    }),
    makeLane(wf, "a%20b", {
      run_id: "00000000-0000-4000-8000-000000000105",
      folder: "pct-finished",
      name: "pct-finished",
      started_at: "2026-12-25T11:00:00Z",
      last_event_at: "2026-12-25T11:15:00Z",
      ended_at: "2026-12-25T11:15:00Z",
    }),
  ];

  const makeDetail = (hideOff: boolean, evalsOn: boolean) => ({
    format: 1,
    workflows: [workflowDoc(wf, { lanes: 5, lanes_on: evalsOn ? 4 : 3, runs: 7, hide_off: hideOff })],
    lanes: [
      laneDoc(wf, "a b", {
        on: true,
        status: "waiting",
        latest: "2026-12-25T13:20:00+00:00",
        ordering: {
          run: "space-finished",
          run_id: "00000000-0000-4000-8000-000000000104",
          saved_at: "2026-12-25T13:20:00.000000+00:00",
          activity_ms: Date.parse("2026-12-25T13:20:00Z"),
        },
      }),
      laneDoc(wf, "a%20b", {
        on: false,
        status: "off",
        latest: "2026-12-25T11:15:00+00:00",
        ordering: {
          run: "pct-finished",
          run_id: "00000000-0000-4000-8000-000000000105",
          saved_at: "2026-12-25T11:15:00.000000+00:00",
          activity_ms: Date.parse("2026-12-25T11:15:00Z"),
        },
      }),
      laneDoc(wf, "control-plane", {
        on: true,
        status: "done",
        latest: "2026-12-26T15:45:00+00:00",
        // Hosted detail only knows the older ended run cp-finished while app has open cp-running.
        ordering: {
          run: "cp-finished",
          run_id: "00000000-0000-4000-8000-000000000199",
          saved_at: "2026-12-26T15:30:00.000000+00:00",
          activity_ms: Date.parse("2026-12-26T15:45:00Z"),
        },
      }),
      laneDoc(wf, "control/plane", {
        on: true,
        status: "done",
        latest: "2026-12-25T16:00:00+00:00",
        ordering: {
          run: "slash-finished-pr",
          run_id: "00000000-0000-4000-8000-000000000102",
          saved_at: "2026-12-25T11:40:00.000000+00:00",
          activity_ms: Date.parse("2026-12-25T16:00:00Z"),
        },
      }),
      laneDoc(wf, "evals-prod", {
        on: evalsOn,
        status: evalsOn ? "working" : "off",
        // Legacy latest carries the earlier plan's 14:00Z, while ordering.activity_ms uses the 12:10Z run save time.
        latest: "2026-12-25T14:00:00+00:00",
        ordering: {
          run: "ep-newer-queued-build",
          run_id: "00000000-0000-4000-8000-000000000103",
          saved_at: "2026-12-25T12:10:00.000000+00:00",
          activity_ms: Date.parse("2026-12-25T12:10:00Z"),
        },
      }),
    ],
    runs: [],
    rounds: [],
    tracker: [],
  });

  stubApp(wf, appLanes, OWNER);
  const svc = stubRefinement({ status: 200, body: makeDetail(false, true) });
  mountWorkflow(wf);

  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual(["control-plane", "control/plane", "a b", "evals-prod", "a%20b"]);
  });
  expect(screen.getByRole("link", { name: "control/plane" })).toHaveAttribute("href", `/tasks/workflows/${wf}/lanes/control%2Fplane`);
  expect(screen.getByRole("link", { name: "a b" })).toHaveAttribute("href", `/tasks/workflows/${wf}/lanes/a%20b`);
  expect(screen.getByRole("link", { name: "a%20b" })).toHaveAttribute("href", `/tasks/workflows/${wf}/lanes/a%2520b`);

  // With Hide Off enabled and evals-prod off but holding an older open run, evals-prod stays visible while a%20b hides.
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${wf}`));
  svc.answer = { status: 200, body: makeDetail(true, false) };
  act(() => {
    emitChange([`refinement:${wf}`]);
  });
  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual(["control-plane", "control/plane", "a b", "evals-prod"]);
  });
  expect(within(screen.getByRole("listitem", { name: "evals-prod lane" })).queryByText("newest running")).toBeNull();
});

it("preserves app activity for app-only, reopened, microsecond-mismatched, display-name-colliding, and crossed start/end runs", async () => {
  const appLanes = [
    makeLane(SHOP, "app-only-lane", {
      run_id: "00000000-0000-4000-8000-000000000201",
      folder: "f-app-only",
      last_event_at: "2026-12-21T16:00:00Z",
      ended_at: "2026-12-21T16:00:00Z",
    }),
    makeLane(SHOP, "crossed-lane", {
      run_id: "00000000-0000-4000-8000-000000000202",
      folder: "f-crossed-late-start",
      started_at: "2026-12-21T12:59:00Z",
      last_event_at: "2026-12-21T13:00:00Z",
      ended_at: "2026-12-21T13:00:00Z",
    }),
    makeLane(SHOP, "reended-same-uuid", {
      run_id: "00000000-0000-4000-8000-000000000203",
      folder: "f-reended",
      last_event_at: "2026-12-21T12:00:00.123999Z",
      ended_at: "2026-12-21T12:00:00.123999Z",
    }),
    makeLane(SHOP, "display-name-trap", {
      run_id: "00000000-0000-4000-8000-000000000204",
      folder: "f-actual-folder",
      name: "r-trap",
      last_event_at: "2026-12-21T11:00:00Z",
      ended_at: "2026-12-21T11:00:00Z",
    }),
    makeLane(SHOP, "reopened-lane", {
      run_id: "00000000-0000-4000-8000-000000000205",
      folder: "f-reopened",
      last_event_at: "2026-12-21T10:00:00Z",
      ended_at: null,
    }),
    makeLane(SHOP, "matched-lane", {
      run_id: "00000000-0000-4000-8000-000000000206",
      folder: "f-matched",
      last_event_at: "2026-12-21T09:00:00Z",
      ended_at: "2026-12-21T09:00:00Z",
    }),
  ];

  const detail = {
    format: 1,
    workflows: [workflowDoc(SHOP)],
    lanes: [
      laneDoc(SHOP, "crossed-lane", {
        ordering: {
          run: "f-crossed-early-start",
          run_id: "00000000-0000-4000-8000-000000000299",
          saved_at: "2026-12-21T14:00:00.000000+00:00",
          activity_ms: Date.parse("2026-12-21T23:00:00Z"),
        },
      }),
      laneDoc(SHOP, "reended-same-uuid", {
        ordering: {
          run: "f-reended",
          run_id: "00000000-0000-4000-8000-000000000203",
          saved_at: "2026-12-21T12:00:00.123001+00:00",
          activity_ms: Date.parse("2026-12-21T21:00:00Z"),
        },
      }),
      laneDoc(SHOP, "display-name-trap", {
        ordering: {
          run: "r-trap",
          run_id: "00000000-0000-4000-8000-000000000204",
          saved_at: "2026-12-21T11:00:00.000000+00:00",
          activity_ms: Date.parse("2026-12-21T22:00:00Z"),
        },
      }),
      laneDoc(SHOP, "reopened-lane", {
        ordering: {
          run: "f-reopened",
          run_id: "00000000-0000-4000-8000-000000000205",
          saved_at: "2026-12-21T10:00:00.000000+00:00",
          activity_ms: Date.parse("2026-12-21T20:00:00Z"),
        },
      }),
      laneDoc(SHOP, "matched-lane", {
        ordering: {
          run: "f-matched",
          run_id: "00000000-0000-4000-8000-000000000206",
          saved_at: "2026-12-21T09:00:00.000000+00:00",
          activity_ms: Date.parse("2026-12-21T15:00:00Z"),
        },
      }),
    ],
    runs: [],
    rounds: [],
    tracker: [],
  };

  stubApp(SHOP, appLanes, OWNER);
  stubRefinement({ status: 200, body: detail });
  mountWorkflow(SHOP);

  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual([
      "app-only-lane",
      "matched-lane",
      "crossed-lane",
      "reended-same-uuid",
      "display-name-trap",
      "reopened-lane",
    ]);
  });
});

it("keeps original order on legacy responses, revocation, stale app updates, unmount, and leaves MasterPlan unmodified", async () => {
  const appLanes = mixedAppLanes();
  const appOrder = appLanes.map((lane) => lane.name);

  // 1. Legacy response omitting ordering (even with newer legacy latest) preserves app order + trailing service-only lane.
  const legacyDetail = {
    format: 1,
    workflows: [workflowDoc(SHOP)],
    lanes: [
      laneDoc(SHOP, "order_claimed_step_newer", { latest: "2026-12-25T00:00:00+00:00" }),
      laneDoc(SHOP, "order_no_runs", { runs: 0, latest: "2026-12-26T00:00:00+00:00" }),
    ],
    runs: [],
    rounds: [],
    tracker: [],
  };
  const spies = stubApp(SHOP, appLanes, OWNER);
  const svc = stubRefinement({ status: 200, body: legacyDetail });
  const view1 = mountWorkflow(SHOP);
  await waitFor(() => expect(renderedLaneOrder()).toEqual([...appOrder, "order_no_runs"]));

  // 2. Detail with ordering plus MasterPlan group reorders lanes while MasterPlan still renders.
  const group = {
    number: 1,
    done: [{ lane: "order_step_newer", round: "round-step" }],
    review: [],
    waiting: [],
    failed: [],
    missing: [],
    asked: false,
    waits_for_button: false,
    picked: [],
    note: null,
    last: null,
  };
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${SHOP}`));
  svc.answer = { status: 200, body: mixedOrderingDetail(false, { group }) };
  act(() => {
    emitChange([`refinement:${SHOP}`]);
  });
  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual([
      "order_step_newer",
      "order_claimed_step_newer",
      "order_run_newer",
      "order_queued_at_only",
      "order_queued_build_fallback",
      "order_no_runs",
    ]);
  });
  expect(screen.getByRole("region", { name: "Master & rounds" })).toBeInTheDocument();

  // 3. Stale detail + live app lane update with a newer open run promotes that lane immediately via app activity.
  const withNewerOpen = appLanes.map((lane) =>
    lane.name === "order_queued_build_fallback"
      ? makeLane(SHOP, "order_queued_build_fallback", {
          run_id: "00000000-0000-4000-8000-000000000999",
          folder: "r-fresh-open",
          started_at: "2026-12-23T00:00:00Z",
          last_event_at: "2026-12-23T00:05:00Z",
          ended_at: null,
        })
      : lane,
  );
  spies.lanes.mockResolvedValue(withNewerOpen);
  act(() => {
    emitChange([`trace_folder:${SHOP}`]);
  });
  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual([
      "order_queued_build_fallback",
      "order_step_newer",
      "order_claimed_step_newer",
      "order_run_newer",
      "order_queued_at_only",
      "order_no_runs",
    ]);
  });

  // 4. Detail 403 revocation reverts to app order and hides service-only lane; subsequent 503 stays masked.
  spies.lanes.mockResolvedValue(appLanes);
  act(() => {
    emitChange([`trace_folder:${SHOP}`]);
  });
  await waitFor(() => expect(renderedLaneOrder()[0]).toBe("order_step_newer"));

  svc.answer = { status: 403, body: { detail: "Forbidden" } };
  act(() => {
    emitChange([`refinement:${SHOP}`]);
  });
  await waitFor(() => expect(renderedLaneOrder()).toEqual(appOrder));

  svc.answer = { status: 503, body: { detail: "Unavailable" } };
  act(() => {
    emitChange([`refinement:${SHOP}`]);
  });
  await waitFor(() => expect(renderedLaneOrder()).toEqual(appOrder));

  // 5. Unmount and remount with refinement disabled preserves original app order.
  view1.unmount();
  const callsBeforeUnmount = svc.calls.length;
  stubApp(SHOP, appLanes, OWNER, false);
  mountWorkflow(SHOP);
  await waitFor(() => expect(renderedLaneOrder()).toEqual(appOrder));
  await waitFor(() =>
    expect(new Set(svc.calls.slice(callsBeforeUnmount))).toEqual(
      new Set([
        `/refinement/workflows/${SHOP}/database`,
        `/refinement/workflows/${SHOP}/staged-settings?all_lanes=true`,
        `/refinement/workflows/${SHOP}/credentials`,
      ]),
    ),
  );
  expect(recordsOf([mixedOrderingDetail(false) as never], SHOP).lanes[0]?.name).toBe("order_claimed_step_newer");
});

it("orders hosted lanes and canonicalizes requests and SSE subjects when mounted with an uppercase workflow UUID", async () => {
  const lowerWf = "f0000000-0000-4000-8000-000000000010";
  const upperWf = lowerWf.toUpperCase();
  const appLanes = [
    makeLane(lowerWf, "order_run_newer", {
      run_id: "00000000-0000-4000-8000-000000000003",
      folder: "r-plain",
      started_at: "2026-12-21T12:00:00.123789Z",
      last_event_at: "2026-12-21T12:00:00.123789Z",
      ended_at: "2026-12-21T12:00:00.123789Z",
    }),
    makeLane(lowerWf, "order_step_newer", {
      run_id: "00000000-0000-4000-8000-000000000001",
      folder: "r-step",
      started_at: "2026-12-20T10:00:00.123456Z",
      last_event_at: "2026-12-20T10:00:00.123456Z",
      ended_at: "2026-12-20T10:00:00.123456Z",
    }),
  ];
  const detail = {
    format: 1,
    workflows: [workflowDoc(lowerWf, { lanes: 3, runs: 2 })],
    lanes: [
      laneDoc(lowerWf, "order_run_newer", {
        ordering: {
          run: "r-plain",
          run_id: "00000000-0000-4000-8000-000000000003",
          saved_at: "2026-12-21T12:00:00.123789+00:00",
          activity_ms: 1797854400123,
        },
      }),
      laneDoc(lowerWf, "order_step_newer", {
        ordering: {
          run: "r-step",
          run_id: "00000000-0000-4000-8000-000000000001",
          saved_at: "2026-12-20T10:00:00.123456+00:00",
          activity_ms: 1797951600000,
        },
      }),
      laneDoc(lowerWf, "order_no_runs", {
        runs: 0,
        ordering: { run: null, run_id: null, saved_at: null, activity_ms: 0 },
      }),
    ],
    runs: [],
    rounds: [],
    tracker: [],
  };

  const spies = stubApp(lowerWf, appLanes, OWNER);
  const svc = stubRefinement({ status: 200, body: detail });

  mountWorkflow(upperWf);

  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual(["order_step_newer", "order_run_newer", "order_no_runs"]);
  });

  expect(spies.folder).toHaveBeenCalledWith(lowerWf, expect.anything());
  expect(spies.lanes).toHaveBeenCalledWith(lowerWf, expect.anything());
  expect(svc.calls).toContain(`/refinement/workflows/${lowerWf}`);
  expect(streamSubjects()).toContain(`trace_folder:${lowerWf}`);
  expect(streamSubjects()).toContain(`refinement:${lowerWf}`);
  expect(screen.getByRole("link", { name: "order_step_newer" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${lowerWf}/lanes/order_step_newer`,
  );

  // Lowercase refinement SSE notice refreshes the mounted uppercase UUID workflow view.
  svc.answer = {
    status: 200,
    body: {
      ...detail,
      lanes: [
        laneDoc(lowerWf, "order_run_newer", {
          ordering: {
            run: "r-plain",
            run_id: "00000000-0000-4000-8000-000000000003",
            saved_at: "2026-12-21T12:00:00.123789+00:00",
            activity_ms: 1797999999000,
          },
        }),
        laneDoc(lowerWf, "order_step_newer", {
          ordering: {
            run: "r-step",
            run_id: "00000000-0000-4000-8000-000000000001",
            saved_at: "2026-12-20T10:00:00.123456+00:00",
            activity_ms: 1797951600000,
          },
        }),
        laneDoc(lowerWf, "order_no_runs", {
          runs: 0,
          ordering: { run: null, run_id: null, saved_at: null, activity_ms: 0 },
        }),
      ],
    },
  };
  act(() => {
    emitChange([`refinement:${lowerWf}`]);
  });
  await waitFor(() => {
    expect(renderedLaneOrder()).toEqual(["order_run_newer", "order_step_newer", "order_no_runs"]);
  });
});
