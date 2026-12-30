import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { useWorkflowRefinement } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import * as plugins from "@/data/plugin-settings-client";
import { refinementKeys, type WorkflowRecords } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowLaneView } from "./lanes/[lane]/lane-page";
import { WorkflowPageView } from "./workflow-page";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const OWNER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const OTHER = "f0000000-0000-4000-8000-000000000002";
const AGAIN = "Plan the master again from the ticked plans";
const OFFERED = ["lane-round", "lane-older", "master.2"];
const AT = "2026-11-01T08:30:00Z";

/** A signed workflow detail response with a lane named master and no group. */
function detail() {
  return {
    format: 1,
    workflows: [{
      id: WF, name: "Tracked workflow", status: "idle", own: true, problem: null, lanes: 1,
      lanes_on: 1, runs: 1, open: 0, master_due: false, hide_off: false, group: null, actions: [],
    }],
    lanes: [{
      workflow: WF, name: "master", on: true, grouping: "off", status: "done", runs: 1,
      open: 0, next_run: null, latest: null, actions: [],
    }],
    runs: [{
      workflow: WF, lane: "master", name: "saved-run", started_at: "2026-11-01T06:00:00Z",
      saved_at: "2026-11-01T06:59:00Z", finished: true, trace_files: 1, refined: true,
      refined_by: "loop", refined_at: AT, importing_since: null, waiting: null,
      outcomes: null, board: null, rounds: ["lane-round"], round: "lane-round", actions: [],
    }],
    rounds: [{
      id: "lane-round", kind: "lane", workflow: WF, lane: "master", run: "saved-run",
      created_at: AT, status: "plan_ready", retry_of: null, group: null, sources: [],
      agent: { cli: "claude", model: "synthetic-model", effort: "high" },
      stages: [{ label: "plan", position: 1, status: "done", started_at: AT, ended_at: AT }],
      failure: null, actions: [],
    }],
    tracker: [{ round: "lane-round", role: "newest", phase: "plan", at: AT, queued_at: AT, pr_url: null }],
  };
}

/** A grouped detail with two plans from a lane named master and one actual master. */
function pickerDetail(roundIds: readonly string[] | undefined, group: Record<string, unknown> = {}, workflowId = WF) {
  const base = detail();
  const current = { ...base.rounds[0], workflow: workflowId };
  const first = base.tracker[0];
  return {
    ...base,
    workflows: [{
      ...base.workflows[0],
      id: workflowId,
      group: {
        number: 3, done: [], review: [], waiting: [], failed: [], missing: [], picked: [],
        asked: false, waits_for_button: true, note: null, last: null, ...group,
      },
      actions: [
        { id: "master_now", label: "Plan the master now", enabled: false, why_not: "No lane's plan is done yet", input: [] },
        {
          id: "replan", label: AGAIN, enabled: true, why_not: null,
          input: [{ name: "runs", type: "rounds", choices: null, required: true, round_ids: roundIds }],
        },
      ],
    }],
    lanes: base.lanes.map((lane) => ({ ...lane, workflow: workflowId })),
    runs: base.runs.map((run) => ({ ...run, workflow: workflowId })),
    rounds: [
      current,
      { ...current, id: "lane-older", created_at: "2026-10-30T00:00:00Z" },
      { ...current, id: "master.2", kind: "master", group: 2, lane: null, run: null },
      { ...current, id: "unoffered" },
      { ...current, id: "hidden" },
      { ...current, id: "foreign", workflow: workflowId === WF ? OTHER : WF },
    ],
    tracker: [
      first,
      { ...first, round: "lane-older", role: "earlier" },
      { ...first, round: "master.2", role: "master" },
      { ...first, round: "unoffered" },
      { ...first, round: "foreign" },
    ],
  };
}

/** Find each checkbox by its own row's existing plan link. */
function pickedRows() {
  const tracker = within(screen.getByRole("region", { name: "Master & rounds" }));
  return new Map(tracker.getAllByRole("link", { name: "Open" }).flatMap((link) => {
    const row = link.closest("li");
    if (!row) return [];
    const box = within(row).queryByRole("checkbox");
    return box ? [[link.getAttribute("href")!.split("/").at(-1)!, box]] : [];
  }));
}

/** Deliver the workflow's existing change event after its subscription has opened. */
async function refreshTracker() {
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
}

/** Mount the real workflow page while controlling its REST replies. */
function setup() {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (workflowId) => ({
    folder_id: workflowId, owner_id: OWNER, name: "Tracked workflow", created_at: AT, groups: [],
    refinement: { repository: null, lane_repositories: new Map() },
  }));
  const run: runsApi.WorkflowRun = {
    run_id: "stored-run", workflow_id: WF, lane: "master", folder: "saved-run", name: "Existing app run",
    source_url: null, started_at: AT, last_event_at: AT, ended_at: AT,
    session_count: 1, step_count: 1, total_tokens: 1, estimated_cost_usd: null,
  };
  const lanes = vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([
    { name: run.lane, newest: run, runs: 1, has_open_run: false },
  ]);
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([run]);
  const response = { body: detail() as unknown, status: 200 };
  const base = detail();
  const replan = vi.fn<(_body: unknown) => Promise<Response>>().mockImplementation(async () => Response.json(response.body));
  const fetch = vi.fn(/** Answer only routes used by the workflow page. */ async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (init?.method === "POST" && path === `/refinement/workflows/${WF}/replan`) {
      return replan(JSON.parse(String(init.body)));
    }
    if (path === `/refinement/workflows/${WF}` || path === `/refinement/workflows/${OTHER}`) {
      return Response.json(response.body, { status: response.status });
    }
    if (path === "/refinement/workflows") {
      return Response.json([{ format: base.format, workflows: base.workflows, lanes: base.lanes }]);
    }
    if (path.endsWith("/refinements")) {
      return Response.json({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 });
    }
    if (path.includes("/settings")) {
      return Response.json({ format: 1, settings: [], setting_texts: [], setting_defaults: [] });
    }
    if (path.endsWith("/database")) return Response.json({ is_set: false, connections: null });
    if (path.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
    throw new Error(`Unexpected fetch ${String(input)}`);
  });
  vi.stubGlobal("fetch", fetch);
  return { ...liveWrapper(), lanes, response, fetch, replan };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("shows selected saved rounds and the exact plan link even when the app lane read fails", async () => {
  const { lanes, Wrapper } = setup();
  lanes.mockRejectedValue(new DatasetRequestError("Unavailable", 503));
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  expect(await screen.findByText("Could not load this workflow's lanes.")).toBeVisible();
  const tracker = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(tracker.getByRole("link", { name: "Open" })).toHaveAttribute(
    "href", `/tasks/workflows/${WF}/rounds/lane-round`,
  );
  expect(tracker.getByText("Plan ready for review")).toBeVisible();
  expect(screen.queryByRole("region", { name: "Saved rounds" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Master plan" })).toBeNull();
});

it("keeps signed row order, timestamps and links when Hide removes the lane", async () => {
  vi.stubEnv("TZ", "America/Los_Angeles");
  const { response, Wrapper } = setup();
  const base = detail();
  const lane = { ...base.rounds[0], status: "built" };
  const master = { ...lane, id: "earlier-master", kind: "master", lane: null, run: null, group: 2 };
  const current = { ...base.tracker[0] };
  const pr = "https://github.com/example/synthetic/pull/12";
  response.body = {
    ...base,
    workflows: [{ ...base.workflows[0], hide_off: true }],
    lanes: [{ ...base.lanes[0], on: false }],
    runs: [{ ...base.runs[0], name: "newer-run", saved_at: "2026-11-01T09:30:00Z" }, ...base.runs],
    rounds: [
      { ...lane, id: "history-only" }, { ...lane, id: "untimed" }, master,
      { ...lane, id: "tied" }, { ...master, id: "previous-day", group: 1 },
    ],
    tracker: [
      { ...current, round: "untimed", role: "earlier", at: null, queued_at: null, phase: null },
      { ...current, round: "tied", phase: "build", pr_url: pr },
      { ...current, round: "earlier-master", role: "earlier" },
      { ...current, round: "previous-day", role: "master", at: "2026-11-01T06:59:00Z" },
    ],
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const tracker = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(await screen.findByText("Every lane is off: untick Hide to see them.")).toBeVisible();
  expect(tracker.getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent)).toEqual(
    ["Undated", "2026-11-01", "2026-10-31"],
  );
  expect(tracker.getAllByRole("link", { name: "Open" }).map((link) => link.getAttribute("href"))).toEqual(
    ["untimed", "tied", "earlier-master", "previous-day"].map((round) => `/tasks/workflows/${WF}/rounds/${round}`),
  );
  const undated = within(tracker.getByRole("list", { name: "Undated" }));
  expect(undated.queryByText(/Phase/)).toBeNull();
  const [laneRow, masterRow] = within(tracker.getByRole("list", { name: "2026-11-01" })).getAllByRole("listitem")
    .filter((row) => row.querySelector("a"));
  expect(within(laneRow).getByText("master")).toBeVisible();
  expect(within(laneRow).queryByText(/Phase/)).toBeNull();
  expect(within(laneRow).queryByRole("list", { name: "Steps" })).toBeNull();
  expect(within(laneRow).getByText(/^Run saved/).querySelector("time")).toHaveAttribute("datetime", "2026-11-01T06:59:00Z");
  expect(within(laneRow).getByRole("link", { name: "PR" })).toHaveAttribute("href", pr);
  expect(within(masterRow).getByText("Master of group 2")).toBeVisible();
  expect(within(masterRow).getByText("Earlier round")).toBeVisible();
  expect(within(masterRow).queryByText(/^Run saved/)).toBeNull();
});

it("keeps an omitted tracker distinct from an explicit empty tracker", async () => {
  const { response, Wrapper } = setup();
  const base = detail();
  response.body = { ...base, tracker: undefined };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  await screen.findByText("1 lane on · 1 run");
  expect(screen.queryByRole("region", { name: "Master & rounds" })).toBeNull();

  response.body = { ...base, tracker: [] };
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  const tracker = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(tracker.getByText("No rounds to show.")).toBeVisible();
  expect(tracker.queryByRole("link")).toBeNull();
});

it.each([
  { page: "workflow", Page: WorkflowPageView, stored: "master lane", refusal: 401, planLabel: "Open" },
  { page: "lane", Page: WorkflowLaneView, stored: "Existing app run", refusal: 403, planLabel: "Open the plan" },
])("keeps stored $page rows through detail refusal, remount and recovery", async ({ Page, stored, refusal, planLabel }) => {
  const { client, response, Wrapper } = setup();
  /** Remount the same page with the cached query client. */
  const mount = () => render(<Page workflowId={WF} lane="master" />, { wrapper: Wrapper });
  const refused = "You don't have access to these refinement results.";
  const first = mount();
  const plan = { name: planLabel };
  expect(await screen.findByRole("link", plan)).toBeVisible();
  const key = refinementKeys.workflow(OWNER, WF);
  const cached = client.getQueryData<WorkflowRecords>(key);
  expect(cached?.tracker).toHaveLength(1);
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));

  response.status = refusal;
  response.body = { detail: "Denied" };
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText(refused)).toBeVisible();
  expect(screen.queryByRole("link", plan)).toBeNull();
  expect(screen.getByRole("listitem", { name: stored })).toBeVisible();

  response.status = 503;
  first.unmount();
  client.removeQueries({ queryKey: key });
  client.setQueryData(key, cached);
  mount();
  expect(screen.queryByRole("link", plan)).toBeNull();
  expect(await screen.findByRole("listitem", { name: stored })).toBeVisible();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(client.getQueryState(key)?.error).toMatchObject({ status: 503 }));
  expect(screen.queryByRole("link", plan)).toBeNull();

  response.body = detail();
  response.status = 200;
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByRole("link", plan)).toBeVisible();
  expect(screen.queryByText(refused)).toBeNull();
});

it("keeps cached results on a transient failure until a detail refusal hides them", async () => {
  const { response, Wrapper } = setup();
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  expect(await screen.findByRole("region", { name: "Master & rounds" })).toBeVisible();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  response.status = 503;
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Could not refresh refinement results.")).toBeVisible();
  expect(screen.getByRole("region", { name: "Master & rounds" })).toBeVisible();

  response.status = 404;
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Refinement results were not found.")).toBeVisible();
  expect(screen.queryByRole("region", { name: "Master & rounds" })).toBeNull();
});

it("keeps the level-one seed usable before a refusal and hides it after the detail refuses access", async () => {
  const { response, Wrapper } = setup();
  const { result } = renderHook(/** Observe the same refinement cache as the workflow list. */ () =>
    useWorkflowRefinement(WF, OWNER, true), { wrapper: Wrapper });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());
  await waitFor(() => expect(result.current?.records.rounds).toBeNull());
  response.status = 404;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(result.current).toBeNull());
  response.body = detail();
  response.status = 200;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(result.current?.records.rounds?.[0]?.id).toBe("lane-round"));
});

it("uses exact tracker picker IDs in display order and submits in tick order", async () => {
  const { Wrapper, response, replan } = setup();
  response.body = pickerDetail(["master.2", "lane-older", "lane-round", "hidden", "foreign"]);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const send = await screen.findByRole("button", { name: AGAIN });
  const card = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(card.getAllByText("Master of group 2")).toHaveLength(1);
  expect(card.getAllByRole("link", { name: "Open" }).some((link) => link.getAttribute("href") === `/tasks/workflows/${WF}/rounds/master.2`)).toBe(true);
  expect(card.queryByRole("button", { name: "Plan the master again…" })).toBeNull();
  expect(card.getByRole("button", { name: "Plan the master now" })).toBeDisabled();
  expect(send).toBeDisabled();
  const boxes = pickedRows();
  expect([...boxes.keys()]).toEqual(OFFERED);
  expect(boxes.get("lane-older")).toHaveAccessibleName("master");
  expect(boxes.get("master.2")).toHaveAccessibleName("Master of group 2");
  for (const id of ["lane-older", "lane-round", "master.2", "lane-round", "lane-round"]) {
    fireEvent.click(boxes.get(id)!);
  }
  fireEvent.click(send);
  await waitFor(() => expect(replan.mock.calls).toEqual([[{ n: 3, rounds: ["lane-older", "master.2", "lane-round"] }]]));
});

it("leaves the tracker picker empty on explicit empty IDs and keeps the legacy chooser on omission", async () => {
  const { Wrapper, response } = setup();
  response.body = pickerDetail([]);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  expect(await screen.findByRole("button", { name: AGAIN })).toBeDisabled();
  expect(pickedRows().size).toBe(0);
  expect(screen.queryByRole("button", { name: "Plan the master again…" })).toBeNull();

  response.body = pickerDetail(undefined);
  await refreshTracker();
  fireEvent.click(await screen.findByRole("button", { name: "Plan the master again…" }));
  const card = within(screen.getByRole("region", { name: "Master & rounds" }));
  expect(card.getAllByRole("checkbox")).toHaveLength(2);
  expect(pickedRows().size).toBe(0);
  expect(screen.getAllByRole("button", { name: AGAIN })).toHaveLength(1);
});

it("drops unavailable tracker picker ticks and preserves the remaining ticks on refusal", async () => {
  const { Wrapper, response, replan, lanes } = setup();
  lanes.mockRejectedValue(new DatasetRequestError("Unavailable", 503));
  response.body = pickerDetail(OFFERED, { asked: true, picked: ["master.2"], note: { code: "master_failed", summary: "Could not start" } });
  replan.mockResolvedValueOnce(Response.json({ detail: "a master from ticked plans is starting already" }, { status: 409 }));
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const send = await screen.findByRole("button", { name: AGAIN });
  expect(await screen.findByText("Could not load this workflow's lanes.")).toBeVisible();
  fireEvent.click(pickedRows().get("master.2")!);
  fireEvent.click(pickedRows().get("lane-older")!);
  expect(pickedRows().get("lane-round")).not.toBeChecked();
  response.body = pickerDetail(["master.2"]);
  await refreshTracker();
  await waitFor(() => expect([...pickedRows().keys()]).toEqual(["master.2"]));

  response.body = pickerDetail(OFFERED);
  await refreshTracker();
  await waitFor(() => expect([...pickedRows().keys()]).toEqual(OFFERED));
  expect(pickedRows().get("lane-older")).not.toBeChecked();
  expect(pickedRows().get("master.2")).toBeChecked();
  fireEvent.click(send);
  expect(await screen.findByText("A master from ticked plans is starting already")).toBeVisible();
  expect(replan.mock.calls).toEqual([[{ n: 3, rounds: ["master.2"] }]]);
  expect(pickedRows().get("master.2")).toBeChecked();
});

it("keeps the tracker picker press pending through immediate clicks and refresh and retains new ticks", async () => {
  const { Wrapper, response, replan, client } = setup();
  const held = Promise.withResolvers<Response>();
  replan.mockReturnValueOnce(held.promise);
  response.body = pickerDetail(OFFERED);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const send = await screen.findByRole("button", { name: AGAIN });
  fireEvent.click(pickedRows().get("lane-round")!);
  act(() => {
    send.click();
    send.click();
  });
  expect(await screen.findByRole("button", { name: "Sending…" })).toBeDisabled();

  fireEvent.click(pickedRows().get("lane-older")!);
  const busy = pickerDetail(OFFERED, { asked: true, picked: ["lane-round"] });
  busy.workflows[0].actions[1] = { ...busy.workflows[0].actions[1], enabled: false };
  response.body = busy;
  await refreshTracker();
  expect(await screen.findByText("Starting a master plan from the selected plan: master…")).toBeVisible();
  expect(pickedRows().get("lane-older")).toBeChecked();
  fireEvent.click(screen.getByRole("button", { name: "Sending…" }));
  expect(replan.mock.calls).toEqual([[{ n: 3, rounds: ["lane-round"] }]]);

  response.body = pickerDetail(OFFERED);
  await act(async () => held.resolve(Response.json(response.body)));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(pickedRows().get("lane-round")).not.toBeChecked();
  expect(pickedRows().get("lane-older")).toBeChecked();
  fireEvent.click(await screen.findByRole("button", { name: AGAIN }));
  await waitFor(() => expect(replan.mock.calls).toEqual([
    [{ n: 3, rounds: ["lane-round"] }],
    [{ n: 3, rounds: ["lane-older"] }],
  ]));
});

it("keeps the replan press pending when a tracker picker refresh switches to legacy controls", async () => {
  const { Wrapper, response, replan, client } = setup();
  const held = Promise.withResolvers<Response>();
  replan.mockReturnValueOnce(held.promise);
  response.body = pickerDetail(OFFERED);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const send = await screen.findByRole("button", { name: AGAIN });
  fireEvent.click(pickedRows().get("lane-round")!);
  fireEvent.click(send);
  await waitFor(() => expect(replan).toHaveBeenCalledTimes(1));

  response.body = pickerDetail(undefined);
  await refreshTracker();
  fireEvent.click(await screen.findByRole("button", { name: "Plan the master again…" }));
  const legacy = within(screen.getByRole("region", { name: "Master & rounds" }));
  fireEvent.click(legacy.getAllByRole("checkbox")[0]);
  const pending = legacy.getByRole("button", { name: "Sending…" });
  expect(pending).toBeDisabled();
  fireEvent.click(pending);
  expect(replan.mock.calls).toEqual([[{ n: 3, rounds: ["lane-round"] }]]);

  await act(async () => held.resolve(Response.json(response.body)));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(await legacy.findByRole("button", { name: AGAIN })).toBeEnabled();

  response.body = pickerDetail(undefined, { number: 4 });
  await refreshTracker();
  await waitFor(() => expect(legacy.getByRole("button", { name: "Plan the master again…" })).toHaveAttribute("aria-expanded", "false"));
  fireEvent.click(legacy.getByRole("button", { name: "Plan the master again…" }));
  expect(legacy.getByRole("button", { name: AGAIN })).toBeDisabled();
});

it("does not replay a tracker picker selection into a successor group", async () => {
  const { Wrapper, response, replan, client } = setup();
  const held = Promise.withResolvers<Response>();
  replan.mockReturnValueOnce(held.promise);
  response.body = pickerDetail(OFFERED);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const send = await screen.findByRole("button", { name: AGAIN });
  fireEvent.click(pickedRows().get("lane-round")!);
  fireEvent.click(send);
  await waitFor(() => expect(replan).toHaveBeenCalledTimes(1));

  response.body = pickerDetail(OFFERED, { number: 4 });
  await refreshTracker();
  expect(await screen.findByText("Group 4", { exact: true })).toBeVisible();
  expect(pickedRows().get("lane-round")).not.toBeChecked();
  fireEvent.click(pickedRows().get("lane-round")!);
  expect(screen.getByRole("button", { name: "Sending…" })).toBeDisabled();
  await act(async () => held.resolve(Response.json(response.body)));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(pickedRows().get("lane-round")).toBeChecked();
  fireEvent.click(await screen.findByRole("button", { name: AGAIN }));
  await waitFor(() => expect(replan.mock.calls).toEqual([
    [{ n: 3, rounds: ["lane-round"] }],
    [{ n: 4, rounds: ["lane-round"] }],
  ]));
});

it("hides tracker picker controls when ownership or workflow access goes away", async () => {
  const { Wrapper, response } = setup();
  response.body = pickerDetail(OFFERED);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  await screen.findByRole("button", { name: AGAIN });
  fireEvent.click(pickedRows().get("lane-round")!);

  const shared = pickerDetail(undefined);
  response.body = { ...shared, workflows: [{ ...shared.workflows[0], own: false, actions: [] }] };
  act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
  await waitFor(() => {
    expect(screen.getByRole("region", { name: "Master & rounds" })).toBeVisible();
    expect(pickedRows().size).toBe(0);
    expect(screen.queryByRole("button", { name: AGAIN })).toBeNull();
  });

  response.body = pickerDetail(OFFERED);
  act(() => identityStore.setIdentity(identityStore.PRESETS.contributor));
  await screen.findByRole("button", { name: AGAIN });
  expect(pickedRows().get("lane-round")).not.toBeChecked();
  fireEvent.click(pickedRows().get("lane-round")!);
  response.status = 403;
  await refreshTracker();
  expect(await screen.findByText("You don't have access to these refinement results.")).toBeVisible();
  expect(screen.queryByRole("button", { name: AGAIN })).toBeNull();

  response.status = 200;
  await refreshTracker();
  await screen.findByRole("button", { name: AGAIN });
  expect(pickedRows().get("lane-round")).not.toBeChecked();
});

it("does not carry tracker picker ticks to another workflow with the same round IDs", async () => {
  const { Wrapper, response } = setup();
  response.body = pickerDetail(OFFERED);
  const view = render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  await screen.findByRole("button", { name: AGAIN });
  fireEvent.click(pickedRows().get("lane-round")!);
  response.body = pickerDetail(OFFERED, {}, OTHER);
  view.rerender(<WorkflowPageView workflowId={OTHER} />);
  expect(await screen.findByRole("button", { name: AGAIN })).toBeDisabled();
  expect(pickedRows().get("lane-round")).not.toBeChecked();
});

it("shows unconfirmed PR wording on pr_opening and keeps recorded PR links intact", async () => {
  const { Wrapper, response } = setup();
  const base = detail();
  const prUrl = "https://github.com/example-org/original-repo/pull/42";
  response.body = {
    ...base,
    rounds: [
      {
        ...base.rounds[0],
        status: "pr_opening",
        stages: [
          { label: "plan", position: 1, status: "done", started_at: AT, ended_at: AT },
          { label: "build", position: 2, status: "done", started_at: AT, ended_at: AT },
          { label: "pull_request", position: 3, status: "running", started_at: null, ended_at: null },
        ],
      },
      {
        ...base.rounds[0],
        id: "opened-round",
        status: "pr_opened",
        stages: [
          { label: "plan", position: 1, status: "done", started_at: AT, ended_at: AT },
          { label: "build", position: 2, status: "done", started_at: AT, ended_at: AT },
          { label: "pull_request", position: 3, status: "done", started_at: null, ended_at: AT },
        ],
      },
    ],
    tracker: [
      { ...base.tracker[0], phase: "build", pr_url: null },
      { ...base.tracker[0], round: "opened-round", role: "earlier", phase: "build", pr_url: prUrl },
    ],
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  const tracker = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(tracker.getByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(tracker.queryByRole("list", { name: "Steps" })).toBeNull();
  expect(tracker.getByText("PR opened")).toHaveClass("text-ok");
  expect(tracker.getByRole("link", { name: "PR" })).toHaveAttribute("href", prUrl);
  expect(screen.getByRole("region", { name: "Master & rounds" })).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

it("unifies Saved rounds and Master plan into one compact Master & rounds card without duplicating the latest master", async () => {
  const { Wrapper, response } = setup();
  const body = pickerDetail(["lane-round", "master.2"], { missing: ["master"] });
  const prUrl = "https://github.com/example-org/original-repo/pull/77";
  response.body = {
    ...body,
    rounds: body.rounds.map((r) =>
      r.id === "master.2"
        ? { ...r, sources: [{ lane: "master", run: "saved-run", round: "lane-round" }] }
        : r,
    ),
    tracker: [
      { ...body.tracker[0], phase: "plan", pr_url: prUrl },
      { ...body.tracker[2], phase: "plan", pr_url: null },
    ],
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  const card = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(screen.queryByRole("region", { name: "Saved rounds" })).toBeNull();
  expect(screen.queryByRole("region", { name: "Master plan" })).toBeNull();
  expect(card.getByText(/gathering from each lane's next run/)).toHaveTextContent("Group 3 · gathering from each lane's next run");
  // Latest master appears once (with DrawnFrom inline) and tracker rows omit Phase/RoundSteps.
  expect(card.getAllByText("Master of group 2")).toHaveLength(1);
  expect(card.getByText(/Drawn from/)).toBeVisible();
  expect(card.queryByText(/Phase plan/)).toBeNull();
  expect(card.queryByRole("list", { name: "Steps" })).toBeNull();
  expect(card.getAllByRole("link", { name: "Open" })).toHaveLength(2);
  expect(card.getByRole("link", { name: "PR" })).toHaveAttribute("href", prUrl);
  // Both master action buttons sit in one card with one MachineCost line, and empty-group whyNot stays in tooltip.
  const planNow = card.getByRole("button", { name: "Plan the master now" });
  expect(planNow).toBeDisabled();
  expect(planNow).toHaveAttribute("title", "No lane's plan is done yet");
  expect(card.queryByText("No lane's plan is done yet")).toBeNull();
  expect(card.getByRole("button", { name: AGAIN })).toBeDisabled();
  expect(card.getAllByText(/Starting a master runs on a new machine/)).toHaveLength(1);
});

it("hides master, replan, and retry buttons when owned is false even if cached records still carry actions", async () => {
  const { Wrapper, response } = setup();
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: "someone-else", name: "Tracked workflow", created_at: AT, groups: [],
    refinement: { repository: null, lane_repositories: new Map() },
  });
  const body = pickerDetail(["lane-round", "master.2"]);
  response.body = {
    ...body,
    rounds: body.rounds.map((r) =>
      r.id === "master.2"
        ? {
            ...r,
            status: "build_failed",
            actions: [{ id: "retry_build", label: "Retry the build", enabled: true, why_not: null, input: [] }],
          }
        : r,
    ),
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  const card = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(card.getByText("Master of group 2")).toBeVisible();
  expect(card.queryByRole("button")).toBeNull();
  expect(card.queryByRole("checkbox")).toBeNull();
  expect(card.queryByText(/Starting a master runs on a new machine/)).toBeNull();
});

it("shows a newer untracked master inline as the featured fallback even when an older master is tracked", async () => {
  const { Wrapper, response } = setup();
  const base = pickerDetail(["lane-round"]);
  const masterBase = base.rounds.find((r) => r.id === "master.2")!;
  response.body = {
    ...base,
    rounds: [
      base.rounds[0],
      { ...masterBase, id: "master.0", group: 1, created_at: "2026-10-29T08:00:00Z" },
      { ...masterBase, id: "master.1", group: 2, created_at: "2026-10-30T08:00:00Z" },
      { ...masterBase, id: "master.2", group: 3, created_at: "2026-11-01T10:00:00Z" },
    ],
    tracker: [
      base.tracker[0],
      { ...base.tracker[2], round: "master.1", role: "earlier", at: "2026-10-30T08:00:00Z" },
    ],
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  const card = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(card.getByText("Master of group 3")).toBeVisible();
  expect(card.getByText("Master of group 3").closest("details")).toBeNull();
  expect(card.getAllByText("Master of group 2")).toHaveLength(1);
  expect(card.getByText("1 earlier master")).toBeVisible();
  expect(card.getByText("Master of group 1").closest("details")).not.toBeNull();
});

it("keeps the Open link available on a fallback master row while its plan stage is waiting", async () => {
  const { Wrapper, response } = setup();
  const base = pickerDetail(["lane-round"]);
  const masterBase = base.rounds.find((r) => r.id === "master.2")!;
  response.body = {
    ...base,
    rounds: [
      base.rounds[0],
      {
        ...masterBase,
        id: "master.starting",
        launch_phase: "SCHEDULED",
        group: 3,
        status: "starting",
        created_at: "2026-11-01T11:00:00Z",
        stages: [{ label: "plan", position: 1, status: "waiting", started_at: null, ended_at: null }],
      },
    ],
    tracker: [base.tracker[0]],
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  const card = within(await screen.findByRole("region", { name: "Master & rounds" }));
  expect(card.getByText("Master of group 3")).toBeVisible();
  expect(card.getByText("Round starting")).toBeVisible();
  expect(card.getByText("Batch · Scheduled")).toBeVisible();
  expect(
    card.getAllByRole("link", { name: "Open" }).some((link) => link.getAttribute("href") === `/tasks/workflows/${WF}/rounds/master.starting`),
  ).toBe(true);
});

it("clears saved tracker ticks when replan becomes unavailable and later returns within the same group", async () => {
  const { Wrapper, response } = setup();
  response.body = pickerDetail(OFFERED);
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  await screen.findByRole("button", { name: AGAIN });
  fireEvent.click(pickedRows().get("lane-round")!);
  expect(pickedRows().get("lane-round")).toBeChecked();

  // Replan becomes unavailable (e.g. plugin switched off via withoutStarts) while the card stays mounted.
  const withoutReplan = pickerDetail(OFFERED);
  response.body = {
    ...withoutReplan,
    workflows: [{ ...withoutReplan.workflows[0], actions: [withoutReplan.workflows[0].actions[0]] }],
  };
  await refreshTracker();
  await waitFor(() => expect(screen.queryByRole("button", { name: AGAIN })).toBeNull());
  expect(pickedRows().size).toBe(0);

  // Replan returns in the same group: the previously withdrawn tick must stay cleared.
  response.body = pickerDetail(OFFERED);
  await refreshTracker();
  expect(await screen.findByRole("button", { name: AGAIN })).toBeDisabled();
  expect(pickedRows().get("lane-round")).not.toBeChecked();
});

it("renders the round timestamp on featured and earlier fallback master rows", async () => {
  const { Wrapper, response } = setup();
  const base = pickerDetail(["lane-round"]);
  const masterBase = base.rounds.find((r) => r.id === "master.2")!;
  const planEndedAt = "2026-11-01T09:15:00Z";
  const earlierCreatedAt = "2026-10-30T14:30:00Z";
  response.body = {
    ...base,
    rounds: [
      base.rounds[0],
      {
        ...masterBase,
        id: "master.earlier",
        group: 2,
        created_at: earlierCreatedAt,
        stages: [{ label: "plan", position: 1, status: "running", started_at: earlierCreatedAt, ended_at: null }],
      },
      {
        ...masterBase,
        id: "master.latest",
        group: 3,
        created_at: "2026-11-01T08:00:00Z",
        stages: [{ label: "plan", position: 1, status: "done", started_at: "2026-11-01T08:00:00Z", ended_at: planEndedAt }],
      },
    ],
    tracker: [base.tracker[0]],
  };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  const card = within(await screen.findByRole("region", { name: "Master & rounds" }));
  const latestRow = card.getByText("Master of group 3").closest("div")!;
  expect(latestRow.querySelector(`time[datetime="${planEndedAt}"]`)).not.toBeNull();
  const earlierRow = card.getByText("Master of group 2").closest("div")!;
  expect(earlierRow.querySelector(`time[datetime="${earlierCreatedAt}"]`)).not.toBeNull();
});

it("enforces replan.roundIds allowlist in the fallback chooser when tracker is omitted", async () => {
  const { Wrapper, response, replan } = setup();
  const withAllowlist = pickerDetail(["lane-round"]);
  response.body = { ...withAllowlist, tracker: undefined };
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });

  const toggle = await screen.findByRole("button", { name: "Plan the master again…" });
  fireEvent.click(toggle);
  const card = within(screen.getByRole("region", { name: "Master & rounds" }));
  const boxes = card.getAllByRole("checkbox");
  expect(boxes).toHaveLength(1);
  expect(boxes[0].closest("label")?.textContent).toContain("master");
  fireEvent.click(boxes[0]);
  fireEvent.click(card.getByRole("button", { name: AGAIN }));
  await waitFor(() => expect(replan.mock.calls).toEqual([[{ n: 3, rounds: ["lane-round"] }]]));

  // Empty allowlist with omitted tracker keeps the fallback chooser disabled and offers no plans.
  const withEmptyAllowlist = pickerDetail([]);
  response.body = { ...withEmptyAllowlist, tracker: undefined };
  await refreshTracker();
  await waitFor(() => expect(card.getByRole("button", { name: "Plan the master again…" })).toBeDisabled());
});
