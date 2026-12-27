import { act, cleanup, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { useWorkflowRefinement } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import * as plugins from "@/data/plugin-settings-client";
import { refinementKeys, type WorkflowRecords } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowLaneView } from "./lanes/[lane]/lane-page";
import { WorkflowPageView } from "./workflow-page";

const OWNER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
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

/** Mount the real workflow page while controlling its REST replies. */
function setup() {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: OWNER, name: "Tracked workflow", created_at: AT, groups: [],
    refinement: { repository: null, lane_repositories: new Map() },
  });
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
  const fetch = vi.fn(/** Answer only routes used by the workflow page. */ async (input: RequestInfo | URL) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (path === `/refinement/workflows/${WF}`) return Response.json(response.body, { status: response.status });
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
  return { ...liveWrapper(), lanes, response, fetch };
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
  const tracker = within(await screen.findByRole("region", { name: "Saved rounds" }));
  expect(tracker.getByRole("link", { name: "Open the plan" })).toHaveAttribute(
    "href", `/tasks/workflows/${WF}/rounds/lane-round`,
  );
  expect(tracker.getByText("Plan ready for review")).toBeVisible();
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
  const tracker = within(await screen.findByRole("region", { name: "Saved rounds" }));
  expect(await screen.findByText("Every lane is off: untick Hide to see them.")).toBeVisible();
  expect(tracker.getAllByRole("heading", { level: 3 }).map((heading) => heading.textContent)).toEqual(
    ["Undated", "2026-11-01", "2026-10-31"],
  );
  expect(tracker.getAllByRole("link", { name: "Open the plan" }).map((link) => link.getAttribute("href"))).toEqual(
    ["untimed", "tied", "earlier-master", "previous-day"].map((round) => `/tasks/workflows/${WF}/rounds/${round}`),
  );
  const undated = within(tracker.getByRole("list", { name: "Undated" }));
  expect(undated.queryByText(/Phase/)).toBeNull();
  const [laneRow, masterRow] = within(tracker.getByRole("list", { name: "2026-11-01" })).getAllByRole("listitem")
    .filter((row) => row.querySelector("a"));
  expect(within(laneRow).getByText("master")).toBeVisible();
  expect(within(laneRow).getByText("Phase build")).toBeVisible();
  expect(within(laneRow).getByText(/^Run saved/).querySelector("time")).toHaveAttribute("datetime", "2026-11-01T06:59:00Z");
  expect(within(laneRow).getByRole("link", { name: "Open the pull request" })).toHaveAttribute("href", pr);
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
  expect(screen.queryByRole("region", { name: "Saved rounds" })).toBeNull();

  response.body = { ...base, tracker: [] };
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  const tracker = within(await screen.findByRole("region", { name: "Saved rounds" }));
  expect(tracker.getByText("No rounds to show.")).toBeVisible();
  expect(tracker.queryByRole("link")).toBeNull();
});

it.each([
  { page: "workflow", Page: WorkflowPageView, stored: "master lane", refusal: 401 },
  { page: "lane", Page: WorkflowLaneView, stored: "Existing app run", refusal: 403 },
])("keeps stored $page rows through detail refusal, remount and recovery", async ({ Page, stored, refusal }) => {
  const { client, response, Wrapper } = setup();
  /** Remount the same page with the cached query client. */
  const mount = () => render(<Page workflowId={WF} lane="master" />, { wrapper: Wrapper });
  const refused = "You don't have access to these refinement results.";
  const first = mount();
  const plan = { name: "Open the plan" };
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
  expect(await screen.findByRole("region", { name: "Saved rounds" })).toBeVisible();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  response.status = 503;
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Could not refresh refinement results.")).toBeVisible();
  expect(screen.getByRole("region", { name: "Saved rounds" })).toBeVisible();

  response.status = 404;
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Refinement results were not found.")).toBeVisible();
  expect(screen.queryByRole("region", { name: "Saved rounds" })).toBeNull();
});

it("keeps the level-one seed usable before a refusal and hides it after the detail refuses access", async () => {
  const { response, Wrapper } = setup();
  const { result } = renderHook(/** Observe the same refinement cache as the workflow list. */ () =>
    useWorkflowRefinement(WF, OWNER, true), { wrapper: Wrapper });
  await waitFor(() => expect(result.current?.records.rounds).toBeNull());
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  response.status = 404;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(result.current).toBeNull());
  response.body = detail();
  response.status = 200;
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(() => expect(result.current?.records.rounds?.[0]?.id).toBe("lane-round"));
});
