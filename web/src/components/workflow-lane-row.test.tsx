import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { WorkflowPageView } from "@/app/(app)/tasks/workflows/[workflowId]/workflow-page";
import * as plugins from "@/data/plugin-settings-client";
import { DatasetRequestError } from "@/data/dataset-client";
import { refinementCardsKey } from "@/data/refinement-cards-client";
import * as refinementApi from "@/data/refinement-client";
import { recordsOf, type RefinementDocument } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowLane } from "@/data/workflow-runs-client";
import { makeRun } from "@/data/workflow-runs.test-support";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { formatViewerTimestamp } from "@/lib/utils";

import { dropDeletedLaneCaches } from "./workflow-lane-delete";
import { WorkflowLaneRow } from "./workflow-lane-row";

const workflow = "f0000000-0000-4000-8000-000000000010";
const name = "evals-prod";
const folder = "2026-12-ep-newer-queued-build";
const runId = "00000000-0000-4000-8000-000000000003";
const saved = "2026-12-25T12:10:00Z";
const planEnd = "2026-12-25T14:00:00Z";
const queued = "2026-12-25T14:05:00Z";
const planStart = "2026-12-25T13:52:00Z";
const lane: WorkflowLane = {
  name, runs: 2, has_open_run: true,
  newest: {
    run_id: runId, workflow_id: workflow, lane: name, folder, name: "ep-newer-queued-build", source_url: null,
    started_at: "2026-12-25T12:00:00Z", last_event_at: saved, ended_at: saved,
    session_count: 1, step_count: 3, total_tokens: 1200, estimated_cost_usd: null,
  },
};

/** The newest ended run has a queued build after a completed plan. */
function detail(): RefinementDocument {
  return {
    workflows: [{ id: workflow, status: "working", problem: null, lanes_on: 1, runs: 1, master_due: false, group: null, actions: [] }],
    lanes: [{
      workflow, name, on: true, grouping: "off", status: "working", runs: 1, open: 0, next_run: null, actions: [],
      ordering: { run: folder, run_id: runId, saved_at: saved, activity_ms: Date.parse(saved) },
    }],
    runs: [{
      workflow, lane: name, name: folder, saved_at: saved, importing_since: null, waiting: null,
      round: "round-ep-queued", rounds: ["round-ep-queued"], finished: true, trace_files: 2,
      refined: true, refined_by: "loop", refined_at: planEnd, outcomes: null, board: null, actions: [],
    }],
    rounds: [{
      id: "round-ep-queued", kind: "lane", workflow, lane: name, run: folder, group: null, sources: [],
      status: "build_queued", created_at: "2026-12-25T13:50:00Z", retry_of: null,
      agent: { cli: "codex", model: "gpt-6.2-sol", effort: "high" }, failure: null, actions: [],
      stages: [
        { label: "plan", status: "done", started_at: planStart, ended_at: planEnd },
        { label: "build", status: "queued", started_at: null, ended_at: null },
        { label: "pull_request", status: "waiting", started_at: null, ended_at: null },
      ],
    }],
    tracker: [{ round: "round-ep-queued", role: "newest", phase: "build", at: null, queued_at: queued, pr_url: null }],
  };
}

beforeEach(installFakeEventSource);
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

/** Mount the shared row with the same workflow projection as the page. */
function mount(doc: RefinementDocument, app: WorkflowLane | null = lane, linked = false) {
  const { Wrapper } = liveWrapper();
  render(
    <WorkflowLaneRow workflowId={workflow} userId="viewer" name={name} lane={app ?? undefined}
      records={recordsOf([doc], workflow)} owned={false} linked={linked} serviceOn />,
    { wrapper: Wrapper },
  );
  return screen.getByRole("listitem", { name: "evals-prod lane" });
}

/** The queued-build document with the owner's lane switch and grouping offers. */
function ownerDoc(): RefinementDocument {
  const doc = detail();
  doc.lanes![0].actions = [
    { id: "switch", label: "On", enabled: true, why_not: null, input: [{ name: "on", type: "boolean", choices: null, required: true }] },
    { id: "group", label: "Grouping", enabled: true, why_not: null, input: [{ name: "group", type: "choice", choices: ["on", "review", "off"], required: true }] },
  ];
  return doc;
}

/** Mount the row for an owner with optional service records and refinement state. */
function mountRow(aDoc: RefinementDocument | null, app: WorkflowLane | null = lane, owned = true, serviceOn = true) {
  const { Wrapper } = liveWrapper();
  render(
    <WorkflowLaneRow workflowId={workflow} userId="viewer" name={name} lane={app ?? undefined}
      records={aDoc ? recordsOf([aDoc], workflow) : null} owned={owned} linked={false} serviceOn={serviceOn} />,
    { wrapper: Wrapper },
  );
  return screen.getByRole("listitem", { name: "evals-prod lane" });
}

/** The row's status mark, by the name a screen reader says. */
function markOf(row: HTMLElement) {
  const mark = within(row).getByRole("img");
  return [mark.textContent, mark.getAttribute("aria-label")];
}

it.each([
  ["plan_ready", "Plan ready for review"],
  ["not_published", "Not published"],
])("marks a done lane as waiting while its matched round is %s, without a Done chip", (status, words) => {
  const doc = detail();
  doc.lanes[0].status = "done";
  doc.rounds![0].status = status;
  const row = mount(doc);
  expect(markOf(row)).toEqual(["○", "Waiting"]);
  expect(within(row).getByRole("img")).toHaveClass("text-warn");
  expect(within(row).getByText(words)).toBeVisible();
  expect(within(row).queryByText("Done")).toBeNull();
});

it.each([
  ["starting", "working", "●", "Working", "text-accent"],
  ["plan_queued", "working", "●", "Working", "text-accent"],
  ["planning", "working", "●", "Working", "text-accent"],
  ["build_queued", "working", "●", "Working", "text-accent"],
  ["building", "working", "●", "Working", "text-accent"],
  ["pr_opening", "working", "●", "Working", "text-accent"],
  ["plan_failed", "failed", "✕", "Failed", "text-err"],
  ["build_failed", "failed", "✕", "Failed", "text-err"],
  ["pr_failed", "failed", "✕", "Failed", "text-err"],
  ["plan_in_master", "done", "✓", "Done", "text-ok"],
  ["built", "done", "✓", "Done", "text-ok"],
  ["pr_opened", "done", "✓", "Done", "text-ok"],
])("marks a matched %s round and keeps the lane's own chip", (status, laneStatus, glyph, name, color) => {
  const doc = detail();
  doc.lanes[0].status = laneStatus;
  doc.rounds![0].status = status;
  const row = mount(doc);
  expect(markOf(row)).toEqual([glyph, name]);
  expect(within(row).getByRole("img")).toHaveClass(color);
  expect(within(row).getByText(name)).toBeVisible();
});

it.each([
  ["marked by hand", (doc) => { doc.runs![0].round = null; doc.runs![0].refined_by = "user"; }],
  ["mismatched", (doc) => { doc.lanes[0].ordering!.run_id = "00000000-0000-4000-8000-000000000004"; }],
  ["on a round status this page doesn't know", (doc) => { doc.rounds![0].status = "future_status"; }],
] satisfies [string, (doc: RefinementDocument) => void][])("calls a done lane %s unconfirmed and keeps its Done chip", (_, change) => {
  const doc = detail();
  doc.lanes[0].status = "done";
  doc.rounds![0].status = "pr_opened";
  change(doc);
  const row = mount(doc);
  expect(markOf(row)).toEqual(["○", "Result unconfirmed"]);
  expect(within(row).getByText("Done")).toBeVisible();
});

it.each([
  ["working", "●", "Working"],
  ["importing", "●", "Importing"],
  ["failed", "✕", "Failed"],
  ["waiting", "○", "Waiting"],
  ["skipped", "○", "Skipped"],
  ["saving", "○", "Being saved"],
  ["no_runs", "○", "No runs yet"],
])("marks a %s lane with no matched round in its chip's own word", (status, glyph, name) => {
  const doc = detail();
  doc.lanes[0].status = status;
  doc.runs![0].round = null;
  const row = mount(doc);
  expect(markOf(row)).toEqual([glyph, name]);
  expect(within(row).getByText(name)).toBeVisible();
});

it("marks a lane off when its switch is off or the service has no record of it", () => {
  const off = detail();
  off.lanes[0].on = false;
  off.lanes[0].status = "off";
  expect(markOf(mount(off))).toEqual(["○", "Off"]);
  cleanup();
  const absent = detail();
  absent.lanes = [];
  expect(markOf(mount(absent))).toEqual(["○", "Off"]);
});

it("says a lane's refinement status is unknown with no records or a status this page doesn't know", () => {
  const open = { ...lane, newest: { ...lane.newest, ended_at: null } };
  const row = mountRow(null, open, true, false);
  expect(markOf(row)).toEqual(["○", "Refinement status unknown"]);
  expect(within(row).getByText("newest running")).toBeVisible();
  cleanup();
  const doc = detail();
  doc.lanes[0].status = "future_status";
  doc.runs![0].round = null;
  expect(markOf(mount(doc))).toEqual(["○", "Refinement status unknown"]);
});

it("lets only the owner open the lane delete confirmation and Keep closes it without a request", async () => {
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetchMock);
  const row = mountRow(ownerDoc());

  await userEvent.click(within(row).getByRole("button", { name: "Actions for lane evals-prod" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  expect(within(row).getByText(/Delete lane "evals-prod"\?/)).toBeInTheDocument();
  expect(within(row).getByText(/saved lane repository link, database connection and credential overrides/)).toBeInTheDocument();
  expect(within(row).getByText(/Uploaded trace groups, workflow settings and admin-collected sessions stay/)).toBeInTheDocument();

  await userEvent.click(within(row).getByRole("button", { name: "Keep" }));
  expect(within(row).queryByText(/Delete lane "evals-prod"\?/)).toBeNull();
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE")).toEqual([]);
});

it("hides the lane delete menu from a shared reader", () => {
  mountRow(ownerDoc(), lane, false);
  expect(screen.queryByRole("button", { name: "Actions for lane evals-prod" })).toBeNull();
});

it("disables row controls while deleting and restores them with an alert on refusal", async () => {
  let finish!: (response: Response) => void;
  const fetchMock = vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetchMock);
  const row = mountRow(ownerDoc());
  const settings = within(row).getByRole("link", { name: "evals-prod settings" });

  await userEvent.click(within(row).getByRole("button", { name: "Actions for lane evals-prod" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  await userEvent.click(within(row).getByRole("button", { name: "Delete" }));

  expect(await within(row).findByText("Deleting…")).toBeInTheDocument();
  expect(settings).toHaveAttribute("aria-disabled", "true");
  expect(within(row).getByRole("combobox", { name: "Grouping" })).toBeDisabled();
  expect(within(row).getByRole("checkbox", { name: "On" })).toBeDisabled();
  expect(fetchMock).toHaveBeenCalledWith(`/api/ge/workflows/${workflow}/lanes?lane=evals-prod`, { method: "DELETE" });

  finish(Response.json({ detail: "This lane is being deleted. Try again once cleanup finishes." }, { status: 409 }));
  expect(await within(row).findByRole("alert")).toHaveTextContent("This lane is being deleted. Try again once cleanup finishes.");
  expect(settings).not.toHaveAttribute("aria-disabled", "true");
  expect(within(row).getByRole("combobox", { name: "Grouping" })).toBeEnabled();
  expect(within(row).getByRole("checkbox", { name: "On" })).toBeEnabled();
});

it.each([
  ["service-only", null, ownerDoc(), true],
  ["refinement-off", lane, null, false],
] as const)("deletes a %s lane from its row", async (_kind, app, aDoc, serviceOn) => {
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(async () => new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetchMock);
  const row = mountRow(aDoc, app, true, serviceOn);

  await userEvent.click(within(row).getByRole("button", { name: "Actions for lane evals-prod" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  if (serviceOn) {
    expect(within(row).getByText(/active refinement jobs for this lane are stopped now \(their service records are removed about an hour after stopping\)/)).toBeInTheDocument();
  } else {
    expect(within(row).getByText('Delete lane "evals-prod"? Its runs and the traces saved for them are deleted now, and its saved lane repository link, database connection and credential overrides are removed. Uploaded trace groups, workflow settings and admin-collected sessions stay. Pull requests and branches stay in your repository.')).toBeInTheDocument();
  }
  await userEvent.click(within(row).getByRole("button", { name: "Delete" }));
  await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "DELETE")).toHaveLength(1));
  await waitFor(() => expect(within(row).queryByText("Deleting…")).toBeNull());
  expect(within(row).getByRole("button", { name: "Actions for lane evals-prod" })).toBeInTheDocument();
});

it("shows the queued build and the selected save without borrowing the plan or tracker time", () => {
  const row = mount(detail());
  expect(within(row).getByText("Build queued")).toBeVisible();
  expect(row).toHaveTextContent(`Stored: 2 runs · newest run saved ${formatViewerTimestamp(saved)}`);
  expect(row.querySelectorAll("time")).toHaveLength(1);
  expect(row.querySelector("time")).toHaveAttribute("datetime", saved);
  expect(row).not.toHaveTextContent(formatViewerTimestamp(planEnd));
  expect(row).not.toHaveTextContent(formatViewerTimestamp(queued));
  expect(row).not.toHaveTextContent("newest running");
});

const buildStart = "2026-12-25T14:07:00Z";
const buildEnd = "2026-12-25T15:20:00Z";

it.each([
  ["starting", "Round starting", "waiting", "waiting", null, null],
  ["plan_queued", "Plan queued", "queued", "waiting", null, null],
  ["planning", "Planning", "running", "waiting", "Plan started", planStart],
  ["plan_failed", "Plan failed", "failed", "waiting", "Plan ended", planEnd],
  ["plan_ready", "Plan ready for review", "done", "waiting", "Plan ended", planEnd],
  ["plan_in_master", "Plan done · in the master plan", "done", "skipped", "Plan ended", planEnd],
  ["building", "Building", "done", "running", "Build started", buildStart],
  ["build_failed", "Build failed", "done", "failed", "Build ended", buildEnd],
  ["built", "Built", "done", "done", "Build ended", buildEnd],
  ["not_published", "Not published", "done", "done", "Build ended", buildEnd],
  ["pr_failed", "PR failed", "done", "done", "Build ended", buildEnd],
  ["pr_opened", "PR opened", "done", "done", "Build ended", buildEnd],
] as const)("shows %s on the selected round, with its step time when recorded", (status, label, plan, build, verb, time) => {
  const doc = detail();
  const round = doc.rounds![0];
  round.status = status;
  doc.lanes[0].status = status.endsWith("_failed") ? "failed" : ["plan_ready", "plan_in_master", "built", "not_published", "pr_opened"].includes(status) ? "done" : "working";
  round.failure = status.endsWith("_failed") ? { summary: "private error" } : null;
  round.stages = [
    { label: "plan", status: plan, started_at: ["queued", "waiting"].includes(plan) ? null : planStart,
      ended_at: ["done", "failed"].includes(plan) ? planEnd : null },
    { label: "build", status: build, started_at: ["waiting", "skipped"].includes(build) ? null : buildStart,
      ended_at: ["done", "failed"].includes(build) ? buildEnd : null },
    { label: "pull_request", status: status === "pr_failed" ? "failed" : status === "pr_opened" ? "done" : "waiting", started_at: null,
      ended_at: status.startsWith("pr_") ? "2026-12-25T16:00:00Z" : null },
  ];
  const row = mount(doc);
  expect(within(row).getByText(label)).toBeVisible();
  expect(row).not.toHaveTextContent(/private error|Opening the PR|PR status unconfirmed/);
  expect(Array.from(row.querySelectorAll("time"), (el) => el.dateTime)).toEqual(time ? [saved, time] : [saved]);
  if (time) expect(row).toHaveTextContent(`${verb} ${formatViewerTimestamp(time)}`);
});

it.each([false, true])("keeps a completed build time with a pending PR and lane link %s", (linked) => {
  const doc = detail();
  const round = doc.rounds![0];
  round.status = "pr_opening";
  round.stages[1] = { label: "build", status: "done", started_at: buildStart, ended_at: buildEnd };
  round.stages[2].status = "running";
  const row = mount(doc, lane, linked);
  expect(row).toHaveTextContent(`Build ended ${formatViewerTimestamp(buildEnd)}`);
  expect(Boolean(within(row).queryByText("PR status unconfirmed"))).toBe(linked);
  expect(row).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

it("shows the service-only selection across offsets and prefers an import to the old round", () => {
  const doc = detail();
  doc.lanes[0].status = "importing";
  doc.runs![0].saved_at = "2026-12-25T04:10:00.000000-08:00";
  doc.runs![0].importing_since = buildStart;
  const row = mount(doc, null);
  expect(row).toHaveTextContent("Importing");
  expect(row).toHaveTextContent(`Import started ${formatViewerTimestamp(buildStart)}`);
  expect(row).toHaveTextContent(`run saved ${formatViewerTimestamp(saved)}`);
  expect(row).not.toHaveTextContent(/Stored:|Build queued/);
});

it.each([
  ["waiting", "Waiting", null],
  ["skipped", "Skipped", "start"],
  ["saving", "Being saved", null],
  ["done", "Done", "user"],
  ["failed", "Failed", null],
] as const)("keeps %s and the selected save without reviving a historic round", (status, label, refinedBy) => {
  const doc = detail();
  doc.lanes[0].status = status;
  const run = doc.runs![0];
  run.round = null;
  run.finished = status !== "saving";
  run.refined_by = refinedBy;
  run.refined = refinedBy !== null;
  run.waiting = { summary: "private note" };
  const row = mount(doc);
  expect(row).toHaveTextContent(label);
  expect(row).toHaveTextContent(`newest run saved ${formatViewerTimestamp(saved)}`);
  expect(row).not.toHaveTextContent(/Build queued|private note/);
});

it("selects by exact workflow, lane, folder and current round even with identical names", () => {
  const doc = detail();
  const run = doc.runs![0];
  const round = doc.rounds![0];
  const other = "f0000000-0000-4000-8000-000000000011";
  run.rounds.unshift("previous");
  doc.runs!.unshift(
    { ...run, workflow: other, importing_since: buildStart },
    { ...run, lane: "EvalS-prod", importing_since: buildStart },
    { ...run, name: lane.newest.name, importing_since: buildStart },
  );
  doc.rounds!.unshift(
    { ...round, workflow: other, status: "planning" },
    { ...round, id: "previous", status: "plan_failed" },
  );
  const row = mount(doc);
  expect(row).toHaveTextContent("Build queued");
  expect(row).not.toHaveTextContent(/Import started|Planning|Plan failed/);
});

it.each([
  ["older response", (doc) => { delete doc.lanes[0].ordering; }],
  ["off", (doc) => { doc.lanes[0].on = false; doc.lanes[0].status = "off"; }],
  ["missing id", (doc) => { doc.lanes[0].ordering!.run_id = null; }],
  ["different id", (doc) => { doc.lanes[0].ordering!.run_id = "00000000-0000-4000-8000-000000000004"; }],
  ["earlier save", (doc) => { doc.lanes[0].ordering!.saved_at = doc.runs![0].saved_at = "2026-12-25T12:09:59.999999Z"; }],
  ["older run", (doc) => { delete doc.runs![0].saved_at; }],
  ["different microsecond", (doc) => { doc.runs![0].saved_at = "2026-12-25T12:10:00.000001Z"; }],
  ["absent history", (doc) => { doc.runs![0].rounds = []; }],
  ["foreign round", (doc) => { doc.rounds![0].lane = "evals+prod"; }],
  ["other folder", (doc) => { doc.rounds![0].run = "older"; }],
  ["custom round", (doc) => { doc.rounds![0].kind = "custom"; }],
  ["missing round", (doc) => { doc.rounds = []; }],
] satisfies [string, (doc: RefinementDocument) => void][])("falls back to the app row for %s", (_, change) => {
  const doc = detail();
  change(doc);
  const row = mount(doc);
  expect(row).toHaveTextContent(`Stored: 2 runs · newest ${formatViewerTimestamp(saved)}`);
  expect(row).not.toHaveTextContent(/Build queued|run saved/);
});

it("preserves the app start and running label for a reopened run", () => {
  const row = mount(detail(), { ...lane, newest: { ...lane.newest, ended_at: null } });
  expect(row).toHaveTextContent("newest running");
  expect(row).toHaveTextContent(`newest ${formatViewerTimestamp(lane.newest.started_at)}`);
  expect(row).not.toHaveTextContent(/Build queued|run saved/);
});

it.each(["unknown private text", "built"])("omits unsupported details and malformed times for %s", (status) => {
  const doc = detail();
  doc.rounds![0].status = status;
  doc.rounds![0].stages[1].status = "done";
  doc.rounds![0].stages[1].ended_at = "not a time";
  const row = mount(doc);
  expect(row).toHaveTextContent(`newest run saved ${formatViewerTimestamp(saved)}`);
  expect(row).not.toHaveTextContent(/unknown private text|not a time|ended|started/);
  if (status === "built") expect(row).toHaveTextContent("Built");
});

it.each([
  [true, 401],
  [true, 403],
  [false, 404],
] as const)("refreshes owner=%s activity and keeps it hidden after %i and an outage", async (owned, denial) => {
  const viewer = identityStore.PRESETS.contributor;
  identityStore.setIdentity(viewer);
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: workflow, owner_id: owned ? viewer.userId : "other", name: "Shop",
    created_at: saved, groups: [], refinement: { repository: null },
  });
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([lane]);
  const reads = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);
  const initial = detail();
  const updated = detail();
  updated.rounds![0].status = "building";
  updated.rounds![0].stages[1] = { label: "build", status: "running", started_at: buildStart, ended_at: null };
  const fetchDetail = vi.spyOn(refinementApi, "fetchWorkflowRefinement")
    .mockResolvedValueOnce(initial)
    .mockResolvedValueOnce(updated)
    .mockRejectedValueOnce(new DatasetRequestError("Denied", denial))
    .mockRejectedValueOnce(new DatasetRequestError("Unavailable", 503))
    .mockResolvedValue(updated);
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path.endsWith("/refinements")) return Response.json({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 });
    if (path.endsWith("/settings")) return Response.json({ format: 1, settings: [], setting_texts: [], setting_defaults: [] });
    if (path.endsWith("/database")) return Response.json({ is_set: false, connections: null });
    if (path.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
    throw new Error(`Unexpected read ${path}`);
  }));
  const { Wrapper, client } = liveWrapper();
  render(<WorkflowPageView workflowId={workflow} />, { wrapper: Wrapper });
  const row = await screen.findByRole("listitem", { name: "evals-prod lane" });
  expect(await within(row).findByText("Build queued")).toBeVisible();
  expect(Boolean(within(row).queryByRole("link", { name: "evals-prod settings" }))).toBe(owned);
  const subject = `refinement:${workflow}`;
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  act(() => emitChange([subject]));
  expect(await within(row).findByText("Building")).toBeVisible();
  expect(row).toHaveTextContent(`Build started ${formatViewerTimestamp(buildStart)}`);
  act(() => emitChange([subject]));
  const refusal = denial === 404 ? "Refinement results were not found." : "You don't have access to these refinement results.";
  const alert = (await screen.findByText(refusal)).closest('[role="alert"]')!;
  const key = refinementApi.refinementKeys.workflow(viewer.userId, workflow);
  expect(row).not.toHaveTextContent(/Building|Build started|run saved/);
  fireEvent.click(within(alert as HTMLElement).getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(client.getQueryState(key)?.error).toMatchObject({ status: 503 }));
  expect(row).toHaveTextContent(`2 runs · newest ${formatViewerTimestamp(saved)}`);
  expect(row).not.toHaveTextContent(/Building|Build started|run saved/);
  fireEvent.click(within(alert as HTMLElement).getByRole("button", { name: "Retry" }));
  expect(await within(row).findByText("Building")).toBeVisible();
  expect(fetchDetail).toHaveBeenCalledTimes(5);
  expect(reads).not.toHaveBeenCalled();
  expect(streamSubjects().some((key) => key.startsWith("trace_run:"))).toBe(false);
});

it("removes the lane row after the owner confirms deletion on the workflow page", async () => {
  const viewer = identityStore.PRESETS.contributor;
  identityStore.setIdentity(viewer);
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: workflow, owner_id: viewer.userId, name: "Shop",
    created_at: saved, groups: [], refinement: { repository: null },
  });
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValueOnce([lane]).mockResolvedValue([]);
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);
  vi.spyOn(refinementApi, "fetchWorkflowRefinement").mockResolvedValueOnce(ownerDoc()).mockResolvedValue({ ...detail(), lanes: [] });
  const deleted: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (init?.method === "DELETE") {
      deleted.push(path);
      return new Response(null, { status: 204 });
    }
    if (path.endsWith("/refinements")) return Response.json({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 });
    if (path.endsWith("/settings")) return Response.json({ format: 1, settings: [], setting_texts: [], setting_defaults: [] });
    if (path.endsWith("/database")) return Response.json({ is_set: false, connections: null });
    if (path.endsWith("/credentials")) return Response.json({ clis: [], choices: [], picks: [] });
    throw new Error(`Unexpected read ${path}`);
  }));
  const { Wrapper, client } = liveWrapper();
  const olderKey = runsApi.workflowKeys.run(viewer.userId, workflow, "older-run");
  const otherKey = runsApi.workflowKeys.run(viewer.userId, workflow, "other-lane-run");
  const wfWideRunsKey = runsApi.workflowKeys.runs(viewer.userId, workflow);
  const otherLaneRunsKey = runsApi.workflowKeys.runs(viewer.userId, workflow, "other");
  const deletedRowKey = ["workflow-run-row", viewer.userId, workflow, "older-run"] as const;
  const otherRowKey = ["workflow-run-row", viewer.userId, workflow, "other-lane-run"] as const;
  const deletedRun = makeRun({ run_id: "older-run", workflow_id: workflow, lane: name });
  const otherRun = makeRun({ run_id: "other-lane-run", workflow_id: workflow, lane: "other" });
  const deletedSettingsKey = [...refinementApi.refinementKeys.settings(viewer.userId, workflow), name];
  const otherSettingsKey = [...refinementApi.refinementKeys.settings(viewer.userId, workflow), "other"];
  const deletedCredsKey = [...refinementApi.refinementKeys.credentials(viewer.userId, workflow), name];
  const otherCredsKey = [...refinementApi.refinementKeys.credentials(viewer.userId, workflow), "other"];
  const dbKey = refinementApi.refinementKeys.database(viewer.userId, workflow);
  const eventsKey = [...refinementApi.refinementKeys.events(viewer.userId, workflow), { run: "", outcome: "", from: "", to: "" }];
  const deletedRoundKey = refinementApi.refinementKeys.round(viewer.userId, workflow, "round-ep-queued");
  const deletedRoundEvalOfferKey = [...deletedRoundKey, "eval-offer"];
  const masterRoundKey = refinementApi.refinementKeys.round(viewer.userId, workflow, "master-1");
  const masterEvalFormKey = refinementApi.refinementKeys.evalForm(viewer.userId, workflow, "master-1");
  const otherRoundKey = refinementApi.refinementKeys.round(viewer.userId, workflow, "round-other");
  const customEarlierKey = [...refinementApi.refinementKeys.custom(viewer.userId, workflow), "earlier", "c1"];
  const evalFormKey = refinementApi.refinementKeys.evalForm(viewer.userId, workflow, "round-ep-queued");
  const otherEvalFormKey = refinementApi.refinementKeys.evalForm(viewer.userId, workflow, "round-other");
  const listKey = refinementApi.refinementKeys.list(viewer.userId);
  const cardsKey = refinementCardsKey(viewer.userId);
  const traceGroupKey = tracesApi.traceKeys.group(viewer.userId, "group-1");
  const evalsKey = refinementApi.refinementKeys.evals(viewer.userId);

  client.setQueryData(olderKey, deletedRun);
  client.setQueryData(otherKey, otherRun);
  client.setQueryData(deletedRowKey, deletedRun);
  client.setQueryData(otherRowKey, otherRun);
  client.setQueryData(wfWideRunsKey, {
    pages: [{ runs: [deletedRun, otherRun], readAt: 100 }],
    pageParams: [undefined],
  });
  client.setQueryData(otherLaneRunsKey, {
    pages: [{ runs: [otherRun], readAt: 100 }],
    pageParams: [undefined],
  });
  client.setQueryData(deletedSettingsKey, { workflow: [], lane: [] });
  client.setQueryData(otherSettingsKey, { workflow: [], lane: [] });
  client.setQueryData(deletedCredsKey, { clis: [], choices: [], picks: [] });
  client.setQueryData(otherCredsKey, { clis: [], choices: [], picks: [] });
  client.setQueryData(dbKey, {
    is_set: true,
    connections: [
      { lane: name, host: "a.db", port: 5432, database: "a", login: "u", tailnet_id: null, ca_certificate: null },
      { lane: "other", host: "b.db", port: 5432, database: "b", login: "u", tailnet_id: null, ca_certificate: null },
    ],
  });
  client.setQueryData(eventsKey, {
    pages: [{
      events: [
        { id: "e1", at: saved, run: { id: "older-run", lane: name, name: "r1" }, delivery: { state: "delivered", attempts: 1, next_attempt_at: null, delivered_at: saved, problem: null }, result: null },
        { id: "e2", at: saved, run: { id: "other-lane-run", lane: "other", name: "r2" }, delivery: { state: "delivered", attempts: 1, next_attempt_at: null, delivered_at: saved, problem: null }, result: null },
      ],
      next: null,
      results: "ok",
    }],
    pageParams: [undefined],
  });
  client.setQueryData(deletedRoundKey, { id: "round-ep-queued", lane: name });
  client.setQueryData(deletedRoundEvalOfferKey, { offered: true });
  client.setQueryData(masterRoundKey, { id: "master-1", lane: null, sources: [{ lane: name, run: folder, round: "round-ep-queued" }] });
  client.setQueryData(masterEvalFormKey, { source: { repository: null, commit: null } });
  client.setQueryData(otherRoundKey, { id: "round-other", lane: "other" });
  client.setQueryData(customEarlierKey, { pages: [{ rows: [], earlier: 0 }], pageParams: ["c1"] });
  client.setQueryData(evalFormKey, { source: { repository: null, commit: null } });
  client.setQueryData(otherEvalFormKey, { source: { repository: "acme/other", commit: "abc" } });
  client.setQueryData(listKey, { readOrder: 1, rows: new Map(), documents: [] });
  client.setQueryData(cardsKey, { revision: 0, rows: [] });
  client.setQueryData(traceGroupKey, { group_id: "group-1" });
  client.setQueryData(evalsKey, { evals: [], next: null });

  render(<WorkflowPageView workflowId={workflow} />, { wrapper: Wrapper });
  const row = await screen.findByRole("listitem", { name: "evals-prod lane" });

  await userEvent.click(within(row).getByRole("button", { name: "Actions for lane evals-prod" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  await userEvent.click(within(row).getByRole("button", { name: "Delete" }));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "evals-prod lane" })).toBeNull());
  expect(deleted).toEqual([`/api/ge/workflows/${workflow}/lanes?lane=evals-prod`]);
  expect(client.getQueryData(olderKey)).toBeUndefined();
  expect(client.getQueryData(otherKey)).toBeUndefined();
  expect(client.getQueryData(deletedRowKey)).toBeUndefined();
  expect(client.getQueryData(otherRowKey)).toBeUndefined();
  expect(client.getQueryData(wfWideRunsKey)).toBeUndefined();
  expect(client.getQueryData(otherLaneRunsKey)).toBeDefined();
  expect(client.getQueryState(otherLaneRunsKey)?.isInvalidated).toBe(false);
  expect(client.getQueryData(deletedSettingsKey)).toBeUndefined();
  expect(client.getQueryData(otherSettingsKey)).toBeDefined();
  expect(client.getQueryState(otherSettingsKey)?.isInvalidated).toBe(true);
  expect(client.getQueryData(deletedCredsKey)).toBeUndefined();
  expect(client.getQueryData(otherCredsKey)).toBeDefined();
  expect(client.getQueryState(otherCredsKey)?.isInvalidated).toBe(true);
  expect(client.getQueryData(eventsKey)).toBeUndefined();
  expect(client.getQueryData(deletedRoundKey)).toBeUndefined();
  expect(client.getQueryData(deletedRoundEvalOfferKey)).toBeUndefined();
  expect(client.getQueryData(masterRoundKey)).toBeUndefined();
  expect(client.getQueryData(masterEvalFormKey)).toBeUndefined();
  expect(client.getQueryData(otherRoundKey)).toBeUndefined();
  expect(client.getQueryData(customEarlierKey)).toBeUndefined();
  expect(client.getQueryData(evalFormKey)).toBeUndefined();
  expect(client.getQueryData(otherEvalFormKey)).toBeUndefined();
  expect(client.getQueryState(listKey)?.isInvalidated).toBe(true);
  expect(client.getQueryState(cardsKey)?.isInvalidated).toBe(true);
  expect(client.getQueryState(traceGroupKey)?.isInvalidated).toBe(false);
  expect(client.getQueryState(evalsKey)?.isInvalidated).toBe(false);
});

it("shows Settings and staged Grouping on owned off-mode lane rows, reports 409 refusals, and hides both for shared readers", async () => {
  const puts: { path: string; body: unknown }[] = [];
  let refuse = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    if (init?.method === "PUT" && raw.includes(`/refinement/workflows/${workflow}/staged-settings/group`)) {
      puts.push({ path: raw, body: JSON.parse(String(init.body ?? "{}")) });
      if (refuse) return Response.json({ detail: "This lane is being deleted." }, { status: 409 });
      return Response.json({ settings: [] });
    }
    throw new Error(`unexpected fetch ${raw}`);
  }));

  const { Wrapper } = liveWrapper();
  const ownedView = render(
    <ul>
      <WorkflowLaneRow
        workflowId={workflow}
        userId={identityStore.PRESETS.contributor.userId}
        name={name}
        lane={lane}
        records={null}
        owned
        linked={false}
        serviceOn={false}
        stagedGrouping="review"
      />
    </ul>,
    { wrapper: Wrapper },
  );
  const row = screen.getByRole("listitem", { name: `${name} lane` });
  expect(within(row).getByRole("link", { name: `${name} settings` })).toHaveAttribute(
    "href",
    `/tasks/workflows/${workflow}/settings?lane=${name}`,
  );
  const select = within(row).getByRole("combobox", { name: "Grouping" });
  expect(select).toHaveValue("review");
  fireEvent.change(select, { target: { value: "on" } });
  await waitFor(() =>
    expect(puts).toEqual([{ path: expect.stringContaining(`/refinement/workflows/${workflow}/staged-settings/group`), body: { value: "on", lane: name } }]),
  );

  refuse = true;
  fireEvent.change(select, { target: { value: "off" } });
  expect(await within(row).findByRole("alert")).toHaveTextContent("This lane is being deleted.");
  ownedView.unmount();

  render(
    <ul>
      <WorkflowLaneRow
        workflowId={workflow}
        userId={identityStore.PRESETS.contributor.userId}
        name={name}
        lane={lane}
        records={null}
        owned={false}
        linked={false}
        serviceOn={false}
      />
    </ul>,
    { wrapper: liveWrapper().Wrapper },
  );
  const sharedRow = screen.getByRole("listitem", { name: `${name} lane` });
  expect(within(sharedRow).queryByRole("link", { name: /settings/i })).toBeNull();
  expect(within(sharedRow).queryByRole("combobox")).toBeNull();
});

it("dropDeletedLaneCaches clears workflow detail caches, removes mounted-page caches on refetchType none, and preserves unrelated caches", async () => {
  const viewer = identityStore.PRESETS.contributor;
  const { client } = liveWrapper();
  const repo = { full_name: "acme/repo", folder: "", linked_at: saved, source_id: "src-1" };
  const lanesKey = runsApi.workflowKeys.lanes(viewer.userId, workflow);
  const folderKey = tracesApi.traceKeys.folder(viewer.userId, workflow);
  const foldersKey = tracesApi.traceKeys.folders(viewer.userId);
  const sharesKey = tracesApi.traceKeys.shares(viewer.userId, workflow);
  const traceLaneKey = tracesApi.traceKeys.lane(viewer.userId, "tl-1");
  const workflowKey = refinementApi.refinementKeys.workflow(viewer.userId, workflow);
  const dbKey = refinementApi.refinementKeys.database(viewer.userId, workflow);
  const customKey = refinementApi.refinementKeys.custom(viewer.userId, workflow);
  const masterRoundKey = refinementApi.refinementKeys.round(viewer.userId, workflow, "master-1");
  const roundPullRequestKey = [...masterRoundKey, "pull-request", "https://example.test/pr/1"];
  const masterEvalFormKey = refinementApi.refinementKeys.evalForm(viewer.userId, workflow, "master-1");
  const tailnetsKey = refinementApi.refinementKeys.tailnets(viewer.userId);
  const evalKey = refinementApi.refinementKeys.eval(viewer.userId, "eval-1");
  const taskFileKey = refinementApi.refinementKeys.taskFile(viewer.userId, "eval-1", "t-1", "a.py");
  const targetKey = refinementApi.refinementKeys.target(viewer.userId, "eval-1", "t-1");

  client.setQueryData(lanesKey, [lane]);
  client.setQueryData(folderKey, {
    folder_id: workflow,
    owner_id: viewer.userId,
    name: "Shop",
    created_at: saved,
    groups: [],
    refinement: { repository: repo, lane_repositories: new Map([[name, repo], ["other", repo]]) },
  });
  client.setQueryData(foldersKey, []);
  client.setQueryData(sharesKey, []);
  client.setQueryData(traceLaneKey, { steps: [] });
  client.setQueryData(workflowKey, recordsOf([ownerDoc()], workflow));
  client.setQueryData(dbKey, { is_set: true, connections: [] });
  client.setQueryData(customKey, { earlier: 0, rows: [] });
  client.setQueryData(masterRoundKey, { id: "master-1", lane: null, sources: [{ lane: name, run: folder, round: "round-ep-queued" }] });
  client.setQueryData(roundPullRequestKey, "open");
  client.setQueryData(masterEvalFormKey, { source: { repository: null, commit: null } });
  client.setQueryData(tailnetsKey, []);
  client.setQueryData(evalKey, { eval: { id: "eval-1" } });
  client.setQueryData(taskFileKey, { text: "x" });
  client.setQueryData(targetKey, { repository: "acme/repo" });

  await dropDeletedLaneCaches(client, viewer.userId, workflow, name, { refetchType: "none" });

  expect(client.getQueryData(lanesKey)).toBeUndefined();
  expect(client.getQueryData(folderKey)).toBeUndefined();
  expect(client.getQueryData(workflowKey)).toBeUndefined();
  expect(client.getQueryData(dbKey)).toBeUndefined();
  expect(client.getQueryData(customKey)).toBeUndefined();
  expect(client.getQueryData(masterRoundKey)).toBeUndefined();
  expect(client.getQueryData(roundPullRequestKey)).toBeUndefined();
  expect(client.getQueryData(masterEvalFormKey)).toBeUndefined();
  for (const untouched of [foldersKey, sharesKey, traceLaneKey, tailnetsKey, evalKey, taskFileKey, targetKey]) {
    expect(client.getQueryState(untouched)?.isInvalidated).toBe(false);
  }
});

it("shows the Batch phase on a matched build", () => {
  const doc = detail();
  Object.assign(doc.rounds![0], { launch_phase: "SCHEDULED" });
  const row = mount(doc);
  expect(within(row).getByText("Build queued")).toBeVisible();
  expect(within(row).getByText("Batch · Scheduled")).toBeVisible();
});
