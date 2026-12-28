import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { WorkflowPageView } from "@/app/(app)/tasks/workflows/[workflowId]/workflow-page";
import { WorkflowLaneRow } from "@/components/workflow-lane-row";
import { DatasetRequestError } from "@/data/dataset-client";
import * as plugins from "@/data/plugin-settings-client";
import type { WorkflowRecords } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowLane, WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

const OWNER = identityStore.PRESETS.contributor.userId;
const SHARED = "shared-viewer-1";
const SHOP = "f0000000-0000-4000-8000-000000000099";
const OTHER = "f0000000-0000-4000-8000-000000000098";

/** A time *minutes* before now, as an ISO timestamp. */
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** Owner switch and group actions matching signed `records-v1.json` payloads. */
function ownerActions() {
  return [
    { id: "switch", label: "On", enabled: true, why_not: null, input: [{ name: "on", type: "boolean", choices: null, required: true }] },
    { id: "group", label: "Grouping", enabled: true, why_not: null, input: [{ name: "group", type: "choice", choices: ["on", "review", "off"], required: true }] },
  ];
}

/** One workflow record matching `records-v1.json` shape. */
function workflowDoc(id: string, name: string, over: Record<string, unknown> = {}) {
  return {
    id,
    name,
    status: "idle",
    own: false,
    problem: null,
    lanes: 1,
    lanes_on: 0,
    runs: 0,
    open: 0,
    master_due: false,
    hide_off: false,
    group: null,
    actions: [],
    ...over,
  };
}

/** One lane record matching `records-v1.json` shape (omits `overrides` when undefined). */
function laneDoc(
  workflow: string,
  name: string,
  over: Record<string, unknown> = {},
): Record<string, unknown> {
  return {
    workflow,
    name,
    on: false,
    grouping: "off",
    status: "off",
    runs: 0,
    open: 0,
    next_run: null,
    latest: null,
    actions: ownerActions(),
    ...over,
  };
}

/** One app run row for level 2 lane summaries. */
function runRow(workflowId: string, laneName: string, name = "nightly"): WorkflowRun {
  return {
    run_id: `r-${workflowId}-${laneName}-${name}`,
    workflow_id: workflowId,
    lane: laneName,
    folder: `f-${name}`,
    name,
    source_url: null,
    started_at: ago(120),
    last_event_at: ago(60),
    ended_at: ago(60),
    session_count: 2,
    step_count: 5,
    total_tokens: 1000,
    estimated_cost_usd: null,
  };
}

/** One level 2 lane summary row from `GET /workflows/{id}/lanes`. */
function laneSummary(workflowId: string, name: string, runs = 3): WorkflowLane {
  return { name, runs, newest: runRow(workflowId, name), has_open_run: false };
}

/** Signed single-lane override fixture matching the records-v1 contract. */
const SIGNED_SINGLE_OVERRIDES = [
  { name: "linear", label: "Linear", value: null },
  { name: "group", label: "Grouping", value: "review" },
  { name: "cli", label: "Agent CLI", value: "codex" },
  { name: "model", label: "Model", value: "other" },
  { name: "effort", label: "Effort", value: "high" },
  { name: "builders", label: "Helper builders", value: 0 },
  { name: "brief", label: "Brief", value: null },
  { name: "extras", label: "Skills and plugins to bundle", value: null },
];

/** Signed multi-lane web override fixture matching the records-v1 contract. */
const SIGNED_SHOP_WEB_OVERRIDES = [
  { name: "group", label: "Grouping", value: "review" },
  { name: "compact_at", label: "Compact at", value: 75 },
  { name: "planners", label: "Planner helpers", value: 0 },
  { name: "builders", label: "Helper builders", value: 2 },
  { name: "notes", label: "Notes", value: null },
  { name: "rules", label: "Rules for this repo", value: null },
];

/** Signed multi-lane worker override fixture matching the records-v1 contract. */
const SIGNED_SHOP_WORKER_OVERRIDES = [
  { name: "stop_at", label: "Stop at", value: "pr" },
  { name: "cli", label: "Agent CLI", value: "agy" },
  { name: "model", label: "Model", value: "gemini-4-neon" },
  { name: "effort", label: "Effort", value: "high" },
];

/** Signed second-workflow web override fixture matching the records-v1 contract. */
const SIGNED_OTHER_WEB_OVERRIDES = [
  { name: "group", label: "Grouping", value: "on" },
  { name: "builders", label: "Helper builders", value: 8 },
];

/** Stub `/refinement/` routes and record all GET paths and POST bodies. */
function stubRefinement(
  detailByWorkflow: Record<string, Record<string, unknown>>,
  onPost?: (path: string, body: unknown) => Record<string, unknown>,
) {
  const calls: string[] = [];
  const posts: [string, unknown][] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
      if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
      const method = init?.method ?? "GET";
      if (method === "POST") {
        const body = init?.body ? (JSON.parse(String(init.body)) as unknown) : undefined;
        posts.push([path, body]);
        const answer = onPost ? onPost(path, body) : { format: 1, settings: [] };
        return new Response(JSON.stringify(answer), { status: 200 });
      }
      calls.push(path);
      if (path.endsWith("/refinements")) {
        return new Response(
          JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }),
          { status: 200 },
        );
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
      const id = path.split("/")[3] ?? "";
      return new Response(JSON.stringify(detailByWorkflow[id] ?? { format: 1, workflows: [], lanes: [], runs: [], rounds: [] }), {
        status: 200,
      });
    }),
  );
  return { calls, posts };
}

/** Mock app folder and lanes endpoints for one or more workflows. */
function mockWorkflows(
  entries: Record<string, { name: string; owner?: string; lanes: WorkflowLane[] }>,
) {
  const folderSpy = vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (id) => {
    const entry = entries[id];
    if (!entry) throw new DatasetRequestError("Not found", 404);
    return {
      folder_id: id,
      owner_id: entry.owner ?? OWNER,
      name: entry.name,
      created_at: "2026-12-04T10:00:00Z",
      groups: [],
      refinement: { repository: null },
    };
  });
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockImplementation(async (id) => entries[id]?.lanes ?? []);
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);
  return { folderSpy };
}

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  ["owner", OWNER, ownerActions()],
  ["shared viewer", SHARED, []],
])(
  "renders signed single-lane explicit settings in service order for %s with explicit zero, withheld label-only, and single Grouping",
  async (_role, ownerId, actions) => {
    mockWorkflows({ [SHOP]: { name: "shop", owner: ownerId, lanes: [laneSummary(SHOP, "web", 3)] } });
    const ref = stubRefinement({
      [SHOP]: {
        format: 1,
        workflows: [workflowDoc(SHOP, "shop")],
        lanes: [laneDoc(SHOP, "web", { grouping: "review", actions, overrides: SIGNED_SINGLE_OVERRIDES })],
        runs: [],
        rounds: [],
      },
    });
    const { Wrapper } = liveWrapper();
    render(<WorkflowPageView workflowId={SHOP} />, { wrapper: Wrapper });

    const web = within(await screen.findByRole("listitem", { name: "web lane" }));
    const expectedLine =
      "Linear · Agent CLI: codex · Model: other · Effort: high · Helper builders: 0 · Brief · Skills and plugins to bundle";
    const summary = await web.findByText(expectedLine);
    expect(summary.tagName).toBe("P");
    expect(summary).toHaveTextContent(/^Own settings:/);
    expect(summary).not.toHaveAttribute("aria-label");
    expect(summary.textContent).not.toContain("Grouping");
    expect(summary.textContent).not.toContain("null");
    expect(web.getByText(/^Stored: 3 runs · newest /)).toBeInTheDocument();

    if (ownerId === OWNER) {
      expect(web.getByRole("combobox", { name: "Grouping" })).toHaveDisplayValue("Group after review");
      expect(web.getByRole("checkbox", { name: "On" })).not.toBeChecked();
      expect(web.getByRole("link", { name: "web settings" })).toHaveAttribute(
        "href",
        `/tasks/workflows/${SHOP}/settings?lane=web`,
      );
    } else {
      expect(web.getByText("Group after review")).toBeInTheDocument();
      expect(web.queryByRole("combobox")).toBeNull();
      expect(web.queryByRole("checkbox")).toBeNull();
      expect(web.queryByRole("button")).toBeNull();
      expect(web.queryByRole("link", { name: /settings/i })).toBeNull();
    }

    // No per-lane settings requests, no writes, no live trace_run subscriptions.
    expect(ref.calls.filter((p) => p.includes("lane="))).toEqual([]);
    expect(ref.posts).toEqual([]);
    expect(streamSubjects().filter((s) => s.startsWith("trace_run:"))).toEqual([]);
  },
);

it.each([
  ["cleared empty list", []],
  ["omitted legacy overrides", undefined],
  ["group-only override", [{ name: "group", label: "Grouping", value: "review" }]],
])(
  "renders no explicit settings summary and no inheritance claim for %s while keeping controls usable",
  async (_label, overrides) => {
    mockWorkflows({ [SHOP]: { name: "shop", lanes: [laneSummary(SHOP, "web", 2)] } });
    const lane = laneDoc(SHOP, "web", { grouping: "review", ...(overrides !== undefined ? { overrides } : {}) });
    stubRefinement({
      [SHOP]: { format: 1, workflows: [workflowDoc(SHOP, "shop")], lanes: [lane], runs: [], rounds: [] },
    });
    const { Wrapper } = liveWrapper();
    render(<WorkflowPageView workflowId={SHOP} />, { wrapper: Wrapper });

    const webEl = await screen.findByRole("listitem", { name: "web lane" });
    const web = within(webEl);
    expect(await web.findByRole("combobox", { name: "Grouping" })).toHaveDisplayValue("Group after review");
    expect(web.getByRole("checkbox", { name: "On" })).not.toBeChecked();
    expect(web.getByRole("link", { name: "web settings" })).toBeInTheDocument();
    expect(web.getByText(/^Stored: 2 runs · newest /)).toBeInTheDocument();
    // Only the Stored paragraph exists; no second summary paragraph and no inheritance wording.
    expect(webEl.querySelectorAll("p")).toHaveLength(1);
    expect(webEl.textContent).not.toMatch(/the workflow's|inherit|Own settings/i);
  },
);

it("renders newly supplied unknown settings (modified synthetic variant) in supplied order without a field registry", async () => {
  mockWorkflows({ [SHOP]: { name: "shop", lanes: [laneSummary(SHOP, "web", 1)] } });
  const newlySupplied = [
    { name: "custom_budget", label: "Custom budget", value: 0 },
    { name: "group", label: "Grouping", value: "on" },
    { name: "future_mode", label: "Future mode", value: "strict" },
    { name: "future_secret", label: "Future secret", value: null },
  ];
  stubRefinement({
    [SHOP]: {
      format: 1,
      workflows: [workflowDoc(SHOP, "shop")],
      lanes: [laneDoc(SHOP, "web", { grouping: "on", overrides: newlySupplied })],
      runs: [],
      rounds: [],
    },
  });
  const { Wrapper } = liveWrapper();
  render(<WorkflowPageView workflowId={SHOP} />, { wrapper: Wrapper });

  const web = within(await screen.findByRole("listitem", { name: "web lane" }));
  expect(await web.findByText("Custom budget: 0 · Future mode: strict · Future secret")).toBeInTheDocument();
  expect(web.getByRole("combobox", { name: "Grouping" })).toHaveDisplayValue("Group");
});

it("keeps two workflows with the same lane name isolated and renders multi-lane signed rows independently", async () => {
  mockWorkflows({
    [SHOP]: {
      name: "shop",
      lanes: [
        laneSummary(SHOP, "web", 4),
        laneSummary(SHOP, "api", 2),
        laneSummary(SHOP, "ios", 1),
        laneSummary(SHOP, "worker", 5),
      ],
    },
    [OTHER]: {
      name: "other",
      lanes: [laneSummary(OTHER, "web", 1)],
    },
  });
  stubRefinement({
    [SHOP]: {
      format: 1,
      workflows: [workflowDoc(SHOP, "shop", { lanes: 4 })],
      lanes: [
        laneDoc(SHOP, "api", { overrides: [] }),
        laneDoc(SHOP, "ios", { overrides: [] }),
        laneDoc(SHOP, "web", { grouping: "review", overrides: SIGNED_SHOP_WEB_OVERRIDES }),
        laneDoc(SHOP, "worker", { overrides: SIGNED_SHOP_WORKER_OVERRIDES }),
      ],
      runs: [],
      rounds: [],
    },
    [OTHER]: {
      format: 1,
      workflows: [workflowDoc(OTHER, "other", { lanes: 1 })],
      lanes: [laneDoc(OTHER, "web", { grouping: "on", overrides: SIGNED_OTHER_WEB_OVERRIDES })],
      runs: [],
      rounds: [],
    },
  });

  const { Wrapper } = liveWrapper();
  const view = render(<WorkflowPageView workflowId={SHOP} />, { wrapper: Wrapper });

  const shopWeb = within(await screen.findByRole("listitem", { name: "web lane" }));
  expect(
    await shopWeb.findByText("Compact at: 75 · Planner helpers: 0 · Helper builders: 2 · Notes · Rules for this repo"),
  ).toBeInTheDocument();
  const shopWorker = within(screen.getByRole("listitem", { name: "worker lane" }));
  expect(
    shopWorker.getByText("Stop at: pr · Agent CLI: agy · Model: gemini-4-neon · Effort: high"),
  ).toBeInTheDocument();
  expect(screen.getByRole("listitem", { name: "api lane" }).querySelectorAll("p")).toHaveLength(1);
  expect(screen.getByRole("listitem", { name: "ios lane" }).querySelectorAll("p")).toHaveLength(1);

  view.unmount();
  render(<WorkflowPageView workflowId={OTHER} />, { wrapper: Wrapper });
  const otherWeb = within(await screen.findByRole("listitem", { name: "web lane" }));
  expect(await otherWeb.findByText("Helper builders: 8")).toBeInTheDocument();
  expect(otherWeb.queryByText(/Compact at/)).toBeNull();
  expect(otherWeb.getByRole("combobox", { name: "Grouping" })).toHaveDisplayValue("Group");
});

it("refreshes overrides live via refinement subject, keeps Grouping/On/HideOff independent, and unmounts on folder 403", async () => {
  const { folderSpy } = mockWorkflows({
    [SHOP]: { name: "shop", lanes: [laneSummary(SHOP, "web", 3)] },
  });
  const detail: Record<string, Record<string, unknown>> = {
    [SHOP]: {
      format: 1,
      workflows: [workflowDoc(SHOP, "shop")],
      lanes: [laneDoc(SHOP, "web", { grouping: "review", overrides: SIGNED_SHOP_WEB_OVERRIDES })],
      runs: [],
      rounds: [],
    },
  };
  const ref = stubRefinement(detail, (path, body) => {
    if (path.endsWith("/settings/group")) {
      detail[SHOP] = {
        format: 1,
        workflows: [workflowDoc(SHOP, "shop")],
        lanes: [
          laneDoc(SHOP, "web", {
            grouping: "off",
            overrides: SIGNED_SHOP_WEB_OVERRIDES.map((e) => (e.name === "group" ? { ...e, value: "off" } : e)),
          }),
        ],
        runs: [],
        rounds: [],
      };
      return { format: 1, settings: [] };
    }
    if (path.endsWith("/settings/hide_off")) {
      detail[SHOP] = {
        ...detail[SHOP],
        workflows: [workflowDoc(SHOP, "shop", { hide_off: (body as { value: string }).value === "on" })],
      };
      return { format: 1, settings: [] };
    }
    return detail[SHOP]!;
  });

  const { Wrapper } = liveWrapper();
  render(<WorkflowPageView workflowId={SHOP} />, { wrapper: Wrapper });

  const web = within(await screen.findByRole("listitem", { name: "web lane" }));
  const expected = "Compact at: 75 · Planner helpers: 0 · Helper builders: 2 · Notes · Rules for this repo";
  expect(await web.findByText(expected)).toBeInTheDocument();

  // Grouping change saves and keeps summary intact without duplicating Grouping.
  await userEvent.selectOptions(web.getByRole("combobox", { name: "Grouping" }), "off");
  await waitFor(() => expect(web.getByRole("combobox", { name: "Grouping" })).toHaveDisplayValue("Separate"));
  expect(web.getByText(expected)).toBeInTheDocument();
  expect(ref.posts).toEqual([[`/refinement/workflows/${SHOP}/settings/group`, { value: "off", lane: "web" }]]);

  // Live refinement notice clearing overrides removes the summary line without claiming inheritance.
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${SHOP}`));
  detail[SHOP] = {
    format: 1,
    workflows: [workflowDoc(SHOP, "shop")],
    lanes: [laneDoc(SHOP, "web", { grouping: "off", overrides: [] })],
    runs: [],
    rounds: [],
  };
  act(() => emitChange([`refinement:${SHOP}`]));
  await waitFor(() => expect(web.queryByText(expected)).toBeNull());
  expect(screen.getByRole("listitem", { name: "web lane" }).textContent).not.toMatch(/the workflow's|inherit/i);

  // Restore overrides, then verify HideOffLanes hides off lane even when overrides exist.
  detail[SHOP] = {
    format: 1,
    workflows: [workflowDoc(SHOP, "shop")],
    lanes: [laneDoc(SHOP, "web", { grouping: "off", overrides: SIGNED_SHOP_WEB_OVERRIDES })],
    runs: [],
    rounds: [],
  };
  act(() => emitChange([`refinement:${SHOP}`]));
  expect(await web.findByText(expected)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("checkbox", { name: "Hide 1 inactive lane that is off" }));
  await waitFor(() => expect(screen.queryByRole("listitem", { name: "web lane" })).toBeNull());
  await userEvent.click(screen.getByRole("checkbox", { name: "Hide 1 inactive lane that is off" }));
  expect(await within(await screen.findByRole("listitem", { name: "web lane" })).findByText(expected)).toBeInTheDocument();

  // Folder 403 revocation immediately unmounts workflow and lane overrides.
  folderSpy.mockRejectedValue(new DatasetRequestError("Forbidden", 403));
  act(() => emitChange([`trace_folder:${SHOP}`]));
  expect(await screen.findByText("You don't have access to this workflow.")).toBeInTheDocument();
  expect(screen.queryByText(expected)).toBeNull();
});

it("renders no overrides summary when WorkflowLaneRow has null records", () => {
  const { Wrapper } = liveWrapper();
  render(
    <ul>
      <WorkflowLaneRow
        workflowId={SHOP}
        userId={OWNER}
        name="web"
        lane={laneSummary(SHOP, "web", 2)}
        records={null as WorkflowRecords | null}
        owned
        linked={false}
        serviceOn={false}
      />
    </ul>,
    { wrapper: Wrapper },
  );
  const row = screen.getByRole("listitem", { name: "web lane" });
  expect(row.querySelectorAll("p")).toHaveLength(0);
  expect(within(row).getByText(/^2 runs · newest /)).toBeInTheDocument();
});

it.each([
  ["owner", OWNER, ownerActions(), true],
  ["shared viewer", SHARED, [], false],
])(
  "hides overrides and tracker on detail 403 -> 503 while keeping stored runs and restores on 200 for %s",
  async (_role, ownerId, actions, isOwner) => {
    mockWorkflows({ [SHOP]: { name: "shop", owner: ownerId, lanes: [laneSummary(SHOP, "web", 3)] } });
    const at = "2026-11-01T08:30:00Z";
    const replanActions = isOwner
      ? [
          { id: "master_now", label: "Plan the master now", enabled: false, why_not: "No lane's plan is done yet", input: [] },
          {
            id: "replan",
            label: "Plan the master again from the ticked plans",
            enabled: true,
            why_not: null,
            input: [{ name: "runs", type: "rounds", choices: null, required: true, round_ids: ["lane-round"] }],
          },
        ]
      : [];
    const okDetail = {
      format: 1,
      workflows: [
        workflowDoc(SHOP, "shop", {
          own: isOwner,
          group: {
            number: 3, done: [], review: [], waiting: [], failed: [], missing: [], picked: [],
            asked: false, waits_for_button: true, note: null, last: null,
          },
          actions: replanActions,
        }),
      ],
      lanes: [laneDoc(SHOP, "web", { grouping: "review", actions, overrides: SIGNED_SHOP_WEB_OVERRIDES })],
      runs: [
        {
          workflow: SHOP, lane: "web", name: "saved-run", started_at: "2026-11-01T06:00:00Z",
          saved_at: "2026-11-01T06:59:00Z", finished: true, trace_files: 1, refined: true,
          refined_by: "loop", refined_at: at, importing_since: null, waiting: null,
          outcomes: null, board: null, rounds: ["lane-round"], round: "lane-round", actions: [],
        },
      ],
      rounds: [
        {
          id: "lane-round", kind: "lane", workflow: SHOP, lane: "web", run: "saved-run",
          created_at: at, status: "plan_ready", retry_of: null, group: null, sources: [],
          agent: { cli: "claude", model: "synthetic-model", effort: "high" },
          stages: [{ label: "plan", position: 1, status: "done", started_at: at, ended_at: at }],
          failure: null, actions: [],
        },
      ],
      tracker: [{ round: "lane-round", role: "newest", phase: "plan", at, queued_at: at, pr_url: null }],
    };

    let detailStatus: 200 | 403 | 503 = 200;
    const detailLog: number[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
        if (path.endsWith("/refinements")) {
          return new Response(
            JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }),
            { status: 200 },
          );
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
        if (path === `/refinement/workflows/${SHOP}`) {
          detailLog.push(detailStatus);
          if (detailStatus === 403) return Response.json({ detail: "Forbidden" }, { status: 403 });
          if (detailStatus === 503) return Response.json({ detail: "Unavailable" }, { status: 503 });
          return Response.json(okDetail, { status: 200 });
        }
        throw new Error(`unexpected fetch ${String(input)}`);
      }),
    );

    const { Wrapper } = liveWrapper();
    render(<WorkflowPageView workflowId={SHOP} />, { wrapper: Wrapper });

    const expectedOverrides = "Compact at: 75 · Planner helpers: 0 · Helper builders: 2 · Notes · Rules for this repo";
    const refusalText = "You don't have access to these refinement results.";

    // 1. Initial 200: overrides, Stored: counts, Master & rounds card, and owner-only replan picker render.
    const web200 = within(await screen.findByRole("listitem", { name: "web lane" }));
    expect(await web200.findByText(expectedOverrides)).toBeInTheDocument();
    expect(web200.getByText(/^Stored: 3 runs · newest /)).toBeInTheDocument();
    const tracker200 = await screen.findByRole("region", { name: "Master & rounds" });
    if (isOwner) {
      expect(within(tracker200).getByRole("button", { name: "Plan the master again from the ticked plans" })).toBeInTheDocument();
    } else {
      expect(within(tracker200).queryByRole("button")).toBeNull();
    }
    expect(detailLog).toEqual([200]);
    await waitFor(() => expect(streamSubjects()).toContain(`refinement:${SHOP}`));

    // 2. Detail 403 via live notice: overrides and Master & rounds disappear while stored runs stay visible.
    detailStatus = 403;
    act(() => emitChange([`refinement:${SHOP}`]));
    const alert403 = (await screen.findByText(refusalText)).closest('[role="alert"]') as HTMLElement;
    expect(alert403).toBeInTheDocument();
    expect(detailLog).toEqual([200, 403]);
    const web403 = within(screen.getByRole("listitem", { name: "web lane" }));
    expect(web403.queryByText(expectedOverrides)).toBeNull();
    expect(web403.getByText(/^3 runs · newest /)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Master & rounds" })).toBeNull();

    // 3. Detail 503 via the detail refusal alert's Retry button: overrides and Master & rounds stay masked.
    detailStatus = 503;
    await userEvent.click(within(alert403).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(detailLog).toEqual([200, 403, 503]));
    const alert503 = screen.getByText(refusalText).closest('[role="alert"]') as HTMLElement;
    expect(alert503).toBeInTheDocument();
    const web503 = within(screen.getByRole("listitem", { name: "web lane" }));
    expect(web503.queryByText(expectedOverrides)).toBeNull();
    expect(web503.getByText(/^3 runs · newest /)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Master & rounds" })).toBeNull();

    // 4. Detail 200 recovery via Retry: overrides, Stored:, and Master & rounds restore cleanly.
    detailStatus = 200;
    await userEvent.click(within(alert503).getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(detailLog).toEqual([200, 403, 503, 200]));
    const webRecovered = within(screen.getByRole("listitem", { name: "web lane" }));
    expect(await webRecovered.findByText(expectedOverrides)).toBeInTheDocument();
    expect(webRecovered.getByText(/^Stored: 3 runs · newest /)).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "Master & rounds" })).toBeInTheDocument();
    expect(screen.queryByText(refusalText)).toBeNull();
  },
);
