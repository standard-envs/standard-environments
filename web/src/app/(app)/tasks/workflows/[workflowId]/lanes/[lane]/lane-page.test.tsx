import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactElement } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { model as catalogModel } from "@/components/agent-selector.test-support";
import { chooseModel, offerModels } from "@/components/loop-model-combobox.test-support";
import { AGY_ID, WORKFLOW_PLUGIN_HREF, workflowCredential, workflowPluginCard } from "@/components/workflow-proxy-line.test-support";
import * as analysesApi from "@/data/analyses-client";
import * as api from "@/data/client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as plugins from "@/data/plugin-settings-client";
import { refinementKeys } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowLaneView } from "./lane-page";
import WorkflowLanePage from "./page";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

/** The plugin cards the reader is shown as the app's live rows hold them. */
const live = vi.hoisted(() => ({ cards: undefined as object[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginCards: (enabled: boolean) => (enabled ? live.cards : undefined),
}));

/** A time *minutes* before now, as the records write one. */
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** Build a workflow record for level 3 tests. */
function workflowRecord(over: Record<string, unknown> = {}) {
  return {
    id: WF, name: "Rex Agent Teams", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 1, runs: 1, open: 1,
    master_due: false, hide_off: false, group: null, actions: [], ...over,
  };
}

/** Build a lane record for level 3 tests. */
function laneRecord(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "off", status: "waiting", runs: 12, open: 3, next_run: null, latest: null,
    actions: [], ...over,
  };
}

/** Build a run record keyed by lane and folder for level 3 tests. */
function record(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, lane: "control-plane", name: `f-${name}`, started_at: ago(200), saved_at: ago(190), finished: true,
    trace_files: 0, refined: false, refined_by: null, refined_at: null, importing_since: null, waiting: null,
    outcomes: null, board: null, rounds: [], round: null, actions: [], ...over,
  };
}

/** Build one stage entry for a refinement round. */
function stage(label: string, position: number, status: string, started?: string, ended?: string) {
  return { label, position, status, started_at: started ?? null, ended_at: ended ?? null };
}

/** Build a lane refinement round fixture. */
function round(id: string, over: Record<string, unknown> = {}) {
  return {
    id, kind: "lane", workflow: WF, lane: "control-plane", run: "f-nightly", created_at: ago(40), status: "planning",
    grouped: false, retry_of: null, group: null, sources: [],
    agent: { cli: "claude", model: "made-up-model", effort: "high", own_login: false },
    stages: [stage("plan", 1, "running", ago(40)), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")],
    failure: null, actions: [], ...over,
  };
}

/** Build grade counts with *over* and zeros elsewhere. */
function tally(over: Record<string, number> = {}) {
  return { outcome: 0, round: 0, finding: 0, reopen: 0, regression: 0, mistake: 0, wrong: 0, ...over };
}

/** Build a run paired with one round in *status*. */
function refinedBy(status: string, over: Record<string, unknown> = {}) {
  return {
    runs: [record("nightly", { refined: true, refined_by: "loop", refined_at: ago(40), rounds: ["r1"], round: "r1" })],
    rounds: [round("r1", { status, ...over })],
  };
}

/** Build a button action record as returned by the refinement service. */
function action(id: string, label: string, over: Record<string, unknown> = {}) {
  return { id, label, enabled: true, why_not: null, input: [], ...over };
}

/** Build a finished run's refine and mark buttons. */
function buttons(refine = "Refine this run") {
  return [action("refine", refine), action("mark_refined", "Refined")];
}

/** Build one app workflow run row for level 3 tests. */
function makeLaneRun(id: string, name: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: id,
    workflow_id: WF,
    lane: "control-plane",
    folder: `f-${name}`,
    name,
    source_url: null,
    started_at: ago(180),
    last_event_at: ago(120),
    ended_at: ago(120),
    session_count: 2,
    step_count: 4,
    total_tokens: 1200,
    estimated_cost_usd: null,
    ...over,
  };
}

type Answer = { status?: number; body: unknown };

/** Build a full refinement workflow response envelope. */
function doc(over: { workflows?: unknown[]; lanes?: unknown[]; runs?: unknown[]; rounds?: unknown[] } = {}): Answer {
  return {
    status: 200,
    body: {
      format: 1,
      workflows: [workflowRecord()],
      lanes: [laneRecord("control-plane")],
      runs: [],
      rounds: [],
      ...over,
    },
  };
}

/** Stand in for the app's `/refinement/` routes and record reads and presses. */
function service(answer: Answer = doc()) {
  const made = {
    answer,
    credentialStatus: 200,
    credentials: { clis: [], choices: [], picks: [] } as object,
    databaseConnections: null as [] | null,
    calls: [] as string[],
    sent: [] as [string, unknown][],
    deleted: [] as string[],
    deleteReply: null as Answer | Promise<Answer> | null,
    press: null as Answer | Promise<Answer> | null,
    /** A read of the records waits for this before it answers. */
    pause: undefined as Promise<void> | undefined,
    settings: { body: { format: 1, settings: [], setting_texts: [], setting_defaults: [] } } as Answer,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const raw = String(input);
    if (raw.includes("/workflows/") && raw.includes("/lanes?lane=") && init?.method === "DELETE") {
      made.deleted.push(raw);
      const reply = made.deleteReply ? await made.deleteReply : null;
      if (!reply) return new Response(null, { status: 204 });
      if (reply.status === 0) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(reply.body), { status: reply.status ?? 204 });
    }
    const path = raw.replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    if ((init?.method ?? "GET") === "PUT" && path.includes("/staged-settings/")) {
      made.sent.push([path, init?.body ? JSON.parse(String(init.body)) : undefined]);
      return Response.json({ settings: [] });
    }
    if ((init?.method ?? "GET") === "POST") {
      made.sent.push([path, init?.body ? JSON.parse(String(init.body)) : undefined]);
      const reply = made.press ? await made.press : made.answer;
      if (reply.status === 0) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(reply.body), { status: reply.status ?? 200 });
    }
    made.calls.push(path);
    if (path.includes("/staged-settings")) {
      return Response.json({ settings: [] });
    }
    if (path.includes("/settings")) {
      return Response.json(made.settings.body, { status: made.settings.status ?? 200 });
    }
    if (path.endsWith("/database")) {
      return new Response(JSON.stringify({ is_set: false, connections: made.databaseConnections }), { status: 200 });
    }
    if (path.includes("/credentials")) {
      return new Response(JSON.stringify(made.credentials), { status: made.credentialStatus });
    }
    await made.pause;
    return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
  }));
  return made;
}

/** Render the words of each step of the row's newest round. */
function steps(withinRow: HTMLElement) {
  const [newest] = within(withinRow).getAllByRole("list", { name: "Steps" });
  return within(newest).getAllByRole("listitem").map((item) => item.textContent);
}

/** Mock folder and run reads and mount level 3 inside the live stream provider. */
function setup({
  lane = "control-plane",
  owner = USER,
  setUp = false,
  linked = false,
  workflowLinked = false,
  runs = [makeLaneRun("r-1", "nightly")],
  page,
}: {
  lane?: string;
  owner?: string;
  setUp?: boolean;
  linked?: boolean;
  workflowLinked?: boolean;
  runs?: WorkflowRun[];
  page?: ReactElement;
} = {}) {
  const folder = { folder_id: WF, owner_id: owner, name: "Rex Agent Teams", created_at: "2026-12-04T10:00:00Z" };
  const repository = { full_name: "acme/skills", folder: "", linked_at: folder.created_at, source_id: null };
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    ...folder,
    groups: [],
    refinement: setUp ? {
      repository: workflowLinked ? repository : null,
      lane_repositories: new Map(linked ? [[lane, repository]] : []),
    } : null,
  });
  const fetchRuns = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs);
  const { Wrapper, client } = liveWrapper();
  const rendered = render(page ?? <WorkflowLaneView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
  return { fetchRuns, rendered, client };
}

beforeEach(() => {
  installFakeEventSource();
  push.mockClear();
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  live.cards = undefined;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it.each([
  { access: "owner", owner: USER, workflowId: WF },
  { access: "owner", owner: USER, workflowId: WF.toUpperCase() },
  { access: "shared reader", owner: "another-user", workflowId: WF.toUpperCase() },
])("refreshes the direct lane for $access at $workflowId on matching notices after ready", async ({ owner, workflowId }) => {
  const folderSubject = "trace_folder:" + WF;
  const workflowSubject = "refinement:" + WF;
  const lane = "Ops%2FMac";
  const page = await WorkflowLanePage({
    params: Promise.resolve({ workflowId, lane: encodeURIComponent(lane) }),
  });
  const made = service(doc());
  const readRun = vi.spyOn(runsApi, "fetchWorkflowRun");
  const readSession = vi.spyOn(runsApi, "streamWorkflowSession");
  const { client, fetchRuns } = setup({ page, owner, lane, setUp: true });
  expect(await screen.findByRole("heading", { name: lane })).toBeInTheDocument();
  await screen.findByRole("listitem", { name: "nightly" });
  await waitFor(() => expect(streamSubjects().map((subject) => subject.toLowerCase())).toContain(workflowSubject));
  const ready = [folderSubject, workflowSubject];
  if (owner === USER) ready.push("gateway_calls:" + USER, "refinement_models:" + USER);
  await act(async () => markReady(ready.sort()));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  const runsBefore = fetchRuns.mock.calls.length;
  /** Count workflow detail reads without counting settings or other reads. */
  const detailReads = () => made.calls.filter((path) => path === "/refinement/workflows/" + WF).length;
  const detailBefore = detailReads();
  fetchRuns.mockResolvedValue([makeLaneRun("r-2", "new run", { lane })]);
  await act(async () => emitChange(["trace_folder:f0000000-0000-4000-8000-000000000099"]));
  expect(fetchRuns).toHaveBeenCalledTimes(runsBefore);
  expect(detailReads()).toBe(detailBefore);

  await act(async () => emitChange([folderSubject]));
  expect(fetchRuns).toHaveBeenCalledTimes(runsBefore + 1);
  expect(fetchRuns).toHaveBeenLastCalledWith(WF, undefined, expect.any(AbortSignal), lane);
  expect(await screen.findByRole("listitem", { name: "new run" })).toBeInTheDocument();

  await act(async () => emitChange([workflowSubject]));
  expect(detailReads()).toBe(detailBefore + 1);
  expect(streamSubjects()).toContain(workflowSubject);
  expect(fetchRuns).toHaveBeenCalledTimes(runsBefore + 1);
  expect(readRun).not.toHaveBeenCalled();
  expect(readSession).not.toHaveBeenCalled();
  expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
});

it("keeps the lane's runs and Plugins link available when the credential read fails", async () => {
  vi.mocked(plugins.fetchOwnPluginPicks).mockResolvedValue([workflowPluginCard(AGY_ID)]);
  vi.spyOn(api, "fetchCredentials").mockRejectedValue(new Error("private failure detail"));
  vi.spyOn(api, "fetchEndpoints").mockResolvedValue([]);
  setup();

  const header = within(await screen.findByRole("banner"));
  expect(await header.findByRole("alert")).toHaveTextContent("Could not load credentials.");
  expect(screen.queryByText(/private failure detail/)).toBeNull();
  expect(header.getByRole("link", { name: "Change Workflow refinement plugin pick in Settings" })).toHaveAttribute("href", WORKFLOW_PLUGIN_HREF);
  expect(await screen.findByRole("link", { name: "nightly" })).toHaveAttribute("href", `/tasks/workflows/${WF}/runs/r-1`);
});

it("renders crumbs, dated runs, End run, and owner Settings link while keeping Refine/Refined hidden when refinement is off", async () => {
  const made = service();
  const { fetchRuns } = setup({
    lane: "control/plane team",
    runs: [
      makeLaneRun("r-open", "live-run", { lane: "control/plane team", ended_at: null }),
      makeLaneRun("r-done", "finished-run", { lane: "control/plane team" }),
    ],
  });

  expect(await screen.findByRole("heading", { name: "control/plane team" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(screen.getByRole("link", { name: "Rex Agent Teams" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings?lane=control%2Fplane%20team`,
  );

  const live = await screen.findByRole("listitem", { name: "live-run" });
  expect(within(live).getByText("running")).toBeInTheDocument();
  expect(within(live).getByRole("link", { name: "live-run" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/runs/r-open`,
  );
  expect(within(live).getByRole("button", { name: "End run" })).toBeInTheDocument();
  expect(within(live).queryByRole("button", { name: "Refine this run" })).toBeNull();
  expect(within(live).queryByRole("checkbox", { name: "Refined" })).toBeNull();

  const done = screen.getByRole("listitem", { name: "finished-run" });
  expect(within(done).queryByText("running")).toBeNull();
  expect(within(done).queryByRole("button", { name: "End run" })).toBeNull();

  expect(fetchRuns).toHaveBeenCalledWith(WF, undefined, expect.any(AbortSignal), "control/plane team");
  expect(made.calls).toContain(`/refinement/workflows/${WF}/database`);
  expect(made.calls).toContain(`/refinement/workflows/${WF}/staged-settings?lane=control%2Fplane%20team`);
  expect(made.calls.some((call) => call.includes("/settings?"))).toBe(false);

  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects()).toContain(`gateway_calls:${USER}`);
  expect(streamSubjects()).not.toContain("trace_run:r-open");
  expect(streamSubjects()).not.toContain("trace_run:r-done");
});

it("refreshes owned lane gateway cost on gateway_calls and omits it for shared readers", async () => {
  service();
  const initialCost = {
    cost_usd: 0.42,
    cost_usd_known: 1,
    call_count: 1,
    unmatched_session_count: 0,
    unmatched_estimated_cost_usd: null,
  };
  const updatedCost = { ...initialCost, cost_usd: 1.25 };
  const { fetchRuns } = setup({
    runs: [makeLaneRun("r-done", "finished-run", { gateway_cost: initialCost })],
  });
  const row = await screen.findByRole("listitem", { name: "finished-run" });
  expect(row).toHaveTextContent("$0.42");
  await waitFor(() => expect(streamSubjects()).toContain(`gateway_calls:${USER}`));
  expect(streamSubjects()).not.toContain("trace_run:r-done");

  fetchRuns.mockResolvedValue([makeLaneRun("r-done", "finished-run", { gateway_cost: updatedCost })]);
  act(() => emitChange([`gateway_calls:${USER}`]));
  await waitFor(() => expect(row).toHaveTextContent("$1.25"));
  expect(streamSubjects()).not.toContain("trace_run:r-done");

  cleanup();
  setup({
    owner: "someone-else",
    runs: [makeLaneRun("r-done", "finished-run")],
  });
  await screen.findByRole("listitem", { name: "finished-run" });
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects()).not.toContain(`gateway_calls:${USER}`);
  expect(streamSubjects()).not.toContain("trace_run:r-done");
});

it("hides End run and Settings from a shared reader even when refinement is on", async () => {
  vi.mocked(plugins.fetchOwnPluginPicks).mockResolvedValue([workflowPluginCard(AGY_ID)]);
  const credentials = vi.spyOn(api, "fetchCredentials").mockResolvedValue([workflowCredential()]);
  service(doc(refinedBy("pr_opened")));
  setup({
    owner: "someone-else",
    setUp: true,
    runs: [makeLaneRun("r-open", "live-run", { ended_at: null })],
  });

  const live = await screen.findByRole("listitem", { name: "live-run" });
  expect(within(live).queryByRole("button", { name: "End run" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Settings" })).toBeNull();
  expect(screen.queryByText("Plugins pick:")).toBeNull();
  expect(plugins.fetchOwnPluginPicks).not.toHaveBeenCalled();
  expect(credentials).not.toHaveBeenCalled();
});

it("shows Settings for owner when refinement is on and encodes literal percent in lane link", async () => {
  service();
  setup({ lane: "a%20b", setUp: true });
  expect(await screen.findByRole("link", { name: "Settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings?lane=a%2520b`,
  );
});

it("pages runs with the lane filter and cursor when Show more is clicked", async () => {
  const firstPage = Array.from({ length: 50 }, (_, index) =>
    makeLaneRun(`r-${index}`, `run-${index}`),
  );
  const { fetchRuns } = setup({ runs: firstPage });
  expect(await screen.findByRole("listitem", { name: "run-0" })).toBeInTheDocument();

  fetchRuns.mockResolvedValueOnce([makeLaneRun("r-50", "run-50")]);
  await userEvent.click(screen.getByRole("button", { name: "Show more" }));

  expect(await screen.findByRole("listitem", { name: "run-50" })).toBeInTheDocument();
  expect(fetchRuns).toHaveBeenLastCalledWith(WF, "r-49", expect.any(AbortSignal), "control-plane");
});

it("shows a building round's steps and updates after a live refinement notice", async () => {
  const made = service(doc(refinedBy("building", {
    stages: [
      stage("plan", 1, "done", ago(60), ago(30)),
      stage("build", 2, "running", ago(12)),
      stage("pull_request", 3, "waiting"),
    ],
  })));
  setup({ setUp: true });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("Building")).toBeInTheDocument();
  expect(within(nightly).getByText(/claude · made-up-model · high · 40m ago/)).toBeInTheDocument();
  expect(steps(nightly)).toEqual(["Plan done 30m ago", "Build running, started 12m ago", "Pull request waiting"]);

  made.answer = doc(refinedBy("pr_opened", {
    stages: [
      stage("plan", 1, "done", ago(60), ago(30)),
      stage("build", 2, "done", ago(12), ago(2)),
      stage("pull_request", 3, "done", undefined, ago(1)),
    ],
  }));
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  expect(await within(nightly).findByText("PR opened")).toBeInTheDocument();
  expect(steps(nightly)).toEqual(["Plan done 30m ago", "Build done 2m ago", "Pull request done 1m ago"]);
  expect(nightly).toBeInTheDocument();
});

it("refreshes on returning to the lane page with no notice", async () => {
  const made = service(doc(refinedBy("building")));
  const { rendered } = setup({ setUp: true });
  expect(await screen.findByText("Building")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());

  rendered.rerender(<></>);
  await waitFor(() => expect(streamSubjects()).not.toContain(`refinement:${WF}`));
  made.answer = doc(refinedBy("pr_opened"));
  rendered.rerender(<WorkflowLaneView workflowId={WF} lane="control-plane" />);

  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());
  expect(await screen.findByText("PR opened")).toBeInTheDocument();
});

it("shows waiting reason, next-to-refine, unsent notice only on ended runs, and grade table", async () => {
  service(doc({
    lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
    runs: [
      record("nightly", {
        trace_files: 192,
        waiting: { code: "no_target", summary: "No target is set in Loop settings." },
        outcomes: {
          counts: tally({ outcome: 2, finding: 5 }),
          seats: [{ seat: "builder", models: ["made-up-model"], pr_rounds: 1, ...tally({ outcome: 2, finding: 5 }) }],
        },
      }),
    ],
  }));
  setup({
    setUp: true,
    runs: [
      makeLaneRun("r-live", "live", { ended_at: null }),
      makeLaneRun("r-1", "nightly"),
      makeLaneRun("r-2", "unsent"),
    ],
  });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("Next to refine")).toBeInTheDocument();
  expect(within(nightly).getByText("No target is set in Loop settings.")).toBeInTheDocument();
  expect(within(nightly).getByText("2 PRs merged · 5 findings")).toBeInTheDocument();
  expect(within(nightly).getByText(/192 trace files/)).toBeInTheDocument();

  const unsent = screen.getByRole("listitem", { name: "unsent" });
  expect(within(unsent).getByRole("button", { name: "Send end report" })).toBeInTheDocument();

  const live = screen.getByRole("listitem", { name: "live" });
  expect(within(live).queryByText(/End report missing/)).not.toBeInTheDocument();
});

it.each([
  { access: "owner", owner: USER, offered: true },
  { access: "shared reader", owner: "someone-else", offered: false },
])("offers Send end report to the $access on an ended run the service has no record of", async ({ owner, offered }) => {
  const end = vi.spyOn(runsApi, "endWorkflowRun").mockResolvedValue({ run_id: "r-2", ended_at: ago(120) });
  const made = service(doc({ runs: [record("nightly")] }));
  const { client } = setup({ setUp: true, owner, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "unsent")] });
  const invalidate = vi.spyOn(client, "invalidateQueries");

  const unsent = await screen.findByRole("listitem", { name: "unsent" });
  const ask = within(unsent).queryByRole("button", { name: "Send end report" });
  expect(within(unsent).getByText("End report missing")).toBeInTheDocument();
  if (!offered) {
    expect(ask).not.toBeInTheDocument();
    return;
  }
  await userEvent.click(ask as HTMLElement);
  expect(within(unsent).getByText(/sends the missing end report/)).toBeInTheDocument();
  let release!: () => void;
  made.pause = new Promise<void>((done) => { release = done; });
  const confirm = within(unsent).getAllByRole("button", { name: "Send end report" });
  await userEvent.click(confirm[confirm.length - 1]);
  await waitFor(() => expect(end).toHaveBeenCalledWith(WF, "control-plane", "unsent"));
  expect(await within(unsent).findByText("End report sent")).toBeInTheDocument();
  made.pause = undefined;
  release();
  expect(within(unsent).getByText("End report sent")).toBeInTheDocument();
  expect(within(unsent).queryByText("End report missing")).not.toBeInTheDocument();
  expect(within(unsent).queryByRole("button", { name: "Send end report" })).not.toBeInTheDocument();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: refinementKeys.workflow(USER, WF) });
});

it("keeps End report missing when the report fails to send", async () => {
  vi.spyOn(runsApi, "endWorkflowRun").mockRejectedValue(new Error("down"));
  service(doc({ runs: [record("nightly")] }));
  setup({ setUp: true, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "unsent")] });
  const unsent = await screen.findByRole("listitem", { name: "unsent" });
  await userEvent.click(await within(unsent).findByRole("button", { name: "Send end report" }));
  await userEvent.click(within(unsent).getAllByRole("button", { name: "Send end report" }).at(-1)!);
  expect(await within(unsent).findByRole("alert")).toHaveTextContent("Could not send the end report.");
  expect(within(unsent).getByText("End report missing")).toBeInTheDocument();
  expect(within(unsent).queryByText("End report sent")).not.toBeInTheDocument();
  expect(within(unsent).getByRole("button", { name: "Send end report" })).toBeInTheDocument();
});

it("brings Send end report back when the records still have no report", async () => {
  vi.spyOn(runsApi, "endWorkflowRun").mockResolvedValue({ run_id: "r-2", ended_at: ago(120) });
  const made = service(doc({ runs: [record("nightly")] }));
  const { client } = setup({ setUp: true, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "unsent")] });
  const unsent = await screen.findByRole("listitem", { name: "unsent" });
  await userEvent.click(await within(unsent).findByRole("button", { name: "Send end report" }));
  await userEvent.click(within(unsent).getByRole("button", { name: "Send end report" }));
  expect(await within(unsent).findByText("End report sent")).toBeInTheDocument();
  // Another run's record changes nothing for this one.
  made.answer = doc({ runs: [record("nightly"), record("other")] });
  await act(async () => {
    await client.invalidateQueries({ queryKey: refinementKeys.workflow(USER, WF) });
  });
  expect(within(unsent).getByText("End report sent")).toBeInTheDocument();
  // A read that had this run's record and a later one that lacks it bring the button back.
  made.answer = doc({ runs: [record("nightly"), record("unsent")] });
  await act(async () => {
    await client.invalidateQueries({ queryKey: refinementKeys.workflow(USER, WF) });
  });
  await waitFor(() => expect(within(unsent).queryByText("End report sent")).not.toBeInTheDocument());
  made.answer = doc({ runs: [record("nightly")] });
  await act(async () => {
    await client.invalidateQueries({ queryKey: refinementKeys.workflow(USER, WF) });
  });
  expect(await within(unsent).findByRole("button", { name: "Send end report" })).toBeInTheDocument();
  expect(within(unsent).queryByText("End report sent")).not.toBeInTheDocument();
});

it("keeps Send end report off while the lane is being deleted", async () => {
  const made = service(doc());
  made.deleteReply = new Promise<Answer>(() => {});
  setup({ setUp: true, runs: [makeLaneRun("r-2", "unsent")] });
  const unsent = await screen.findByRole("listitem", { name: "unsent" });
  const send = await within(unsent).findByRole("button", { name: "Send end report" });
  expect(send).toBeEnabled();
  await userEvent.click(screen.getByRole("button", { name: "Actions for lane control-plane" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete\u2026" }));
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));
  await waitFor(() => expect(send).toBeDisabled());
});

it("sends refine and mark actions and offers plan links and build retries on level 3", async () => {
  const made = service(doc({
    runs: [
      record("nightly", { refined: true, refined_by: "loop", rounds: ["r1"], round: "r1", actions: buttons("Refine again") }),
      record("failed", { rounds: ["r2"], round: "r2" }),
    ],
    rounds: [
      round("r1", { status: "pr_opened", stages: [stage("plan", 1, "done"), stage("build", 2, "done"), stage("pull_request", 3, "done")] }),
      round("r2", { status: "build_failed", actions: [action("retry_build", "Retry the build")] }),
    ],
  }));
  setup({
    setUp: true,
    runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "failed")],
  });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByRole("link", { name: "Open the plan" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/rounds/r1`,
  );
  await userEvent.click(within(nightly).getByRole("button", { name: "Refine again" }));
  await userEvent.click(within(screen.getByRole("listitem", { name: "failed" })).getByRole("button", { name: "Retry the build" }));

  expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/refine`, { lane: "control-plane", run: "f-nightly", seen: "r1" }],
    [`/refinement/workflows/${WF}/rounds/r2/build/retry`, undefined],
  ]);
});

/** The optional input on a known run, alongside the independent mark. */
function agentButtons(label = "Refine this run", why: string | null = null) {
  return [
    action("refine", label, {
      enabled: !why, why_not: why, input: [{ name: "agent", type: "agent", required: false, choices: null }],
    }),
    action("mark_refined", "Refined", { input: [{ name: "refined", type: "boolean", required: true, choices: null }] }),
  ];
}

/** Owner settings with a future CLI and a removable model, in service order. */
function catalog(state: "full" | "removed" | "missing" | "legacy" = "full"): Answer {
  const first = { value: "z-first", efforts: ["high", "low"] };
  const custom = { value: "a-added", efforts: ["low", "max"], added: true };
  const choices = [
    { value: "codex", label: "Codex", models: [{ value: "shared", efforts: ["low"] }] },
    ...(state === "missing" ? [] : [{
      value: "future", label: "Another CLI", models: [first, ...(state === "removed" ? [] : [custom]), { value: "shared", efforts: ["low", "high"] }],
    }]),
  ];
  const settings = [null, "control-plane"].flatMap((lane): object[] => {
    const base = { workflow: WF, lane, help: "", placeholder: null, set: !lane, inherited_from: "workflow", withheld: null };
    const value = { cli: "codex", model: "shared", effort: "low" };
    if (state === "legacy") return [{ ...base, name: "agent", type: "agent", label: "Agent", value, choices }];
    return [
      { ...base, name: "stop_at", type: "choice", label: "Stop at", value: "plan", choices: [
        { value: "plan", label: "The plan" }, { value: "pr", label: "A pull request" },
      ] },
      { ...base, name: "cli", type: "choice", label: "Round CLI", value: value.cli, choices },
      { ...base, name: "model", type: "model", label: "Round model", value: value.model, choices: null },
      { ...base, name: "effort", type: "effort", label: "Round effort", value: value.effort, choices: null },
    ];
  });
  return { body: { format: 1, settings, setting_texts: [], setting_defaults: [] } };
}

/** Ask the mounted settings scope to read a new catalog using its live notice. */
async function refreshCatalog(made: ReturnType<typeof service>, settings: Answer) {
  made.settings = settings;
  const subject = `refinement_models:${USER}`;
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  await act(async () => emitChange([subject]));
}

it("retries a failed lane credential read from the Refine row", async () => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  made.credentialStatus = 503;
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  fireEvent.change(await row.findByRole("combobox", { name: "Round CLI" }), { target: { value: "codex" } });
  await row.findByRole("button", { name: /^Round model:/ });
  expect(await row.findByRole("alert")).toHaveTextContent(/sign-ins and keys/);
  made.credentials = { clis: [offerModels()], choices: [], picks: [] };
  made.credentialStatus = 200;
  fireEvent.click(row.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(row.queryByRole("alert")).toBeNull());
  fireEvent.click(row.getByRole("button", { name: /^Round model:/ }));
  fireEvent.change(row.getByRole("searchbox"), { target: { value: "deepseek" } });
  expect(await row.findByRole("option", { name: "deepseek-v4-pro" })).toBeVisible();
});

it.each(["low", "high"])("keeps a credential model on one Refine override with %s effort and no lane writes", async (effort) => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  made.credentials = { clis: [offerModels()], choices: [], picks: [] };
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  fireEvent.change(await row.findByRole("combobox", { name: "Round CLI" }), { target: { value: "codex" } });
  const button = row.queryByRole("button", { name: /^Round model:/ });
  expect(button).toBeVisible();
  fireEvent.click(button!);
  fireEvent.change(row.getByRole("searchbox"), { target: { value: "deepseek" } });
  fireEvent.click(await row.findByRole("option", { name: "deepseek-v4-pro" }));
  expect(row.queryByText(/Planner.*doesn.t list deepseek-v4-pro/)).toBeVisible();
  expect(row.queryByText(/Builder.*doesn.t list deepseek-v4-pro/)).toBeVisible();
  expect(row.getByRole("link", { name: /lane settings/i })).toHaveAttribute("href", `/tasks/workflows/${WF}/settings?lane=control-plane`);
  const levels = row.getByRole("combobox", { name: "Round effort" });
  if (effort === "high") {
    expect(within(levels).queryByRole("option", { name: "high" })).toBeNull();
    vi.mocked(api.fetchCredentialModels).mockResolvedValue({
      freshness: "fresh", total: 1, items: [{
        ...catalogModel("deepseek-v4-pro"), provider: "deepseek", harborModelName: "deepseek/deepseek-v4-pro",
        displayName: "deepseek-v4-pro", efforts: ["low", "high"],
      }],
    });
    await act(async () => emitChange([`listings:${USER}`]));
    await within(levels).findByRole("option", { name: "high" }, { timeout: 400 });
  }
  fireEvent.change(levels, { target: { value: effort } });
  fireEvent.click(row.getByRole("button", { name: "Refine this run" }));
  await waitFor(() => expect(made.sent).toHaveLength(1), { timeout: 400 });
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/refine`, {
    lane: "control-plane", run: "f-nightly", seen: null, agent: { cli: "codex", model: "deepseek-v4-pro", effort },
  }]]);
});

it("shares one lane catalog across run picks and sends only the chosen row's override", async () => {
  const made = service(doc({ runs: [
    record("nightly", { actions: agentButtons("Refine again"), refined: true, refined_by: "loop", rounds: ["r1"], round: "r1" }),
    record("other", { actions: agentButtons() }),
  ], rounds: [round("r1", { status: "pr_opened", stages: [stage("plan", 1, "done")] })] }));
  made.settings = catalog();
  setup({ setUp: true, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "other")] });
  const nightly = within(await screen.findByRole("listitem", { name: "nightly" }));
  const other = within(screen.getByRole("listitem", { name: "other" }));
  const cli = await nightly.findByRole("combobox", { name: "Round CLI" });
  expect(within(cli).getAllByRole("option").map((option) => option.textContent)).toEqual(["On the lane's CLI", "Codex", "Another CLI"]);
  expect(other.getByRole("combobox", { name: "Round CLI" })).toHaveValue("");
  const path = `/refinement/workflows/${WF}`;
  const read = `${path}/settings?lane=control-plane`;
  expect(made.calls.filter((url) => url.includes("/settings"))).toEqual([read]);
  fireEvent.change(cli, { target: { value: "future" } });
  const model = nightly.getByRole("button", { name: /^Round model:/ });
  const effort = nightly.getByRole("combobox", { name: "Round effort" });
  expect(model).toHaveTextContent("z-first");
  expect(within(effort).getAllByRole("option").map((option) => option.textContent)).toEqual(["Lane default", "high", "low"]);
  expect(within(effort).getAllByRole("option")[0]).toHaveAttribute("value", "");
  chooseModel(model, "a-added");
  fireEvent.change(effort, { target: { value: "low" } });
  await refreshCatalog(made, catalog("removed"));
  await waitFor(() => expect(model).toHaveTextContent("z-first"));
  expect(effort).toHaveValue("low");
  expect(made.calls.filter((url) => url.includes("/settings"))).toEqual([read, read]);
  await userEvent.click(other.getByRole("button", { name: "Refine this run" }));
  await userEvent.click(nightly.getByRole("button", { name: "Refine again" }));
  expect(made.sent).toEqual([
    [`${path}/refine`, { lane: "control-plane", run: "f-other", seen: null }],
    [`${path}/refine`, { lane: "control-plane", run: "f-nightly", seen: "r1", agent: { cli: "future", model: "z-first", effort: "low" } }],
  ]);
  expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
});

it("submits once for two immediate Refine clicks and accepts another press after refusal", async () => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  fireEvent.change(await row.findByRole("combobox", { name: "Round CLI" }), { target: { value: "future" } });
  const refine = row.getByRole("button", { name: "Refine this run" });
  made.press = { status: 409, body: { detail: "a newer round was started" } };
  act(() => {
    refine.click();
    refine.click();
  });
  expect(await row.findByRole("alert")).toHaveTextContent("A newer round was started");
  expect(made.sent).toHaveLength(1);
  made.press = null;
  await userEvent.click(refine);
  const request = [`/refinement/workflows/${WF}/refine`, {
    lane: "control-plane", run: "f-nightly", seen: null, agent: { cli: "future", model: "z-first", effort: "" },
  }];
  expect(made.sent).toEqual([request, request]);
});

it("sends one Mark for immediate and pending clicks and allows a retry after refusal", async () => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  fireEvent.change(await row.findByRole("combobox", { name: "Round CLI" }), { target: { value: "future" } });
  const mark = row.getByRole("button", { name: "Mark as refined" });
  let finish!: (response: Answer) => void;
  made.press = new Promise<Answer>((resolve) => { finish = resolve; });
  act(() => {
    mark.click();
    mark.click();
  });
  expect(await row.findByRole("button", { name: "Sending…" })).toBeDisabled();
  expect(row.getByRole("button", { name: "Refine this run" })).toBeEnabled();
  await userEvent.click(mark);
  const request = [`/refinement/workflows/${WF}/mark`, { lane: "control-plane", run: "f-nightly", refined: true }];
  expect(made.sent).toEqual([request]);
  finish({ status: 409, body: { detail: "cannot mark this run" } });
  expect(await row.findByRole("alert")).toHaveTextContent("Cannot mark this run");
  made.press = null;
  made.answer = doc({ runs: [record("nightly", { refined: true, refined_by: "user", actions: agentButtons("Refine again") })] });
  await userEvent.click(mark);
  expect(await row.findByRole("button", { name: "Mark as not refined" })).toBeEnabled();
  expect(row.queryByRole("alert")).toBeNull();
  expect(made.sent).toEqual([request, request]);
});

it.each([
  ["Mark as refined", "Refine this run", "mark", "refine"],
  ["Refine this run", "Mark as refined", "refine", "mark"],
])("keeps the %s retry pending when the other action starts before redraw", async (first, second, path, otherPath) => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  const retry = await row.findByRole("button", { name: first });
  const other = row.getByRole("button", { name: second });
  made.press = { status: 409, body: { detail: "run changed" } };
  await userEvent.click(retry);
  expect(await row.findByRole("alert")).toHaveTextContent("Run changed");

  let finish!: (response: Answer) => void;
  made.press = new Promise<Answer>((resolve) => { finish = resolve; });
  act(() => {
    retry.click();
    other.click();
  });
  await waitFor(() => expect(other).toBeDisabled());
  expect(retry).toBeDisabled();
  expect(row.queryByRole("alert")).toBeNull();
  finish({ body: {} });
  await waitFor(() => expect(other).toBeEnabled());
  expect(await row.findByRole("button", { name: first })).toBeEnabled();
  made.press = null;
  await userEvent.click(retry);
  expect(made.sent.map(([url]) => url.split("/").at(-1))).toEqual([path, path, otherPath, path]);
});

it("clears a missing CLI permanently and keeps the pending press through catalog changes", async () => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  const cli = await row.findByRole("combobox", { name: "Round CLI" });
  fireEvent.change(cli, { target: { value: "future" } });
  let finish!: (response: Answer) => void;
  made.press = new Promise<Answer>((resolve) => { finish = resolve; });
  await userEvent.click(row.getByRole("button", { name: "Refine this run" }));
  await refreshCatalog(made, catalog("missing"));
  await waitFor(() => expect(cli).toHaveValue(""));
  expect(row.getByRole("button", { name: "Sending…" })).toBeDisabled();
  expect(row.getAllByRole("combobox")).toHaveLength(1);
  finish({ status: 422, body: { detail: "no such model" } });
  expect(await row.findByRole("alert")).toHaveTextContent("No such model");
  await refreshCatalog(made, catalog());
  await within(cli).findByRole("option", { name: "Another CLI" });
  expect(cli).toHaveValue("");
  made.press = null;
  await userEvent.click(row.getByRole("button", { name: "Refine this run" }));
  const base = { lane: "control-plane", run: "f-nightly", seen: null };
  expect(made.sent.map(([, body]) => body)).toEqual([
    { ...base, agent: { cli: "future", model: "z-first", effort: "" } }, base,
  ]);
});

it("hides a refused lane catalog through a 503 and keeps the stored run usable", async () => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog("legacy");
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  fireEvent.change(await row.findByRole("combobox", { name: "Agent" }), { target: { value: "future" } });
  expect(row.getByRole("button", { name: /^Model:/ })).toHaveTextContent("z-first");
  await refreshCatalog(made, { status: 403, body: { detail: "denied" } });
  await screen.findByText("You don't have access to these settings.");
  expect(row.queryByRole("combobox")).toBeNull();
  await refreshCatalog(made, { status: 503, body: { detail: "unavailable" } });
  await waitFor(() => expect(made.calls.filter((url) => url.includes("/settings"))).toHaveLength(3));
  await userEvent.click(row.getByRole("button", { name: "Refine this run" }));
  expect(row.queryByRole("combobox")).toBeNull();
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/refine`, { lane: "control-plane", run: "f-nightly", seen: null }]]);
  await refreshCatalog(made, catalog("legacy"));
  expect(await row.findByRole("combobox", { name: "Agent" })).toHaveValue("");
});

it("keeps a settings write refusal through two remounts, outages and manual cache updates", async () => {
  const lane = "control-plane";
  const key = [...refinementKeys.settings(USER, WF), lane];
  const path = `/refinement/workflows/${WF}`;
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  const { rendered, client } = setup({ setUp: true, lane });
  const row = () => within(screen.getByLabelText("nightly"));
  const card = () => within(screen.getByLabelText("Loop settings for control-plane"));
  await screen.findByLabelText("nightly");
  fireEvent.change(await row().findByRole("combobox", { name: "Round CLI" }), { target: { value: "future" } });
  const cached = client.getQueryData(key);
  expect(cached).toBeDefined();
  made.press = { status: 403, body: { detail: "Denied" } };
  fireEvent.change(card().getByLabelText("Stop at", { selector: "select" }), { target: { value: "pr" } });
  await card().findByText("You don't have access to these settings.");
  expect(row().queryByRole("combobox")).toBeNull();
  expect(made.sent).toEqual([[`${path}/settings/stop_at`, { value: "pr", lane }]]);

  made.press = null;
  made.settings = { status: 503, body: {} };
  for (const attempt of [1, 2]) {
    rendered.rerender(<div />);
    expect(client.getQueryCache().find({ queryKey: key })?.getObserversCount()).toBe(0);
    if (attempt === 2) {
      client.removeQueries({ queryKey: key, exact: true });
      expect(client.getQueryState(key)).toBeUndefined();
      client.setQueryData(key, cached);
    }
    rendered.rerender(<WorkflowLaneView workflowId={WF} lane={lane} />);
    await screen.findByText("Refine this run");
    await waitFor(() => expect(client.getQueryState(key)?.error).toMatchObject({ status: 503 }));
    expect(made.calls.filter((url) => url.includes("/settings"))).toHaveLength(attempt + 1);
    expect(card().queryByLabelText("Stop at", { selector: "select" })).toBeNull();
    expect(row().queryByRole("combobox")).toBeNull();
    act(() => { client.setQueryData(key, cached); });
    rendered.rerender(<WorkflowLaneView workflowId={WF} lane={lane} />);
    expect(card().queryByLabelText("Stop at", { selector: "select" })).toBeNull();
    expect(row().queryByRole("combobox")).toBeNull();
  }
  const run = { lane, run: "f-nightly" };
  fireEvent.click(row().getByRole("button", { name: "Mark as refined" }));
  fireEvent.click(await row().findByRole("button", { name: "Refine this run" }));
  await waitFor(() => expect(made.sent).toHaveLength(3));
  expect(made.sent.slice(1)).toEqual([[`${path}/mark`, { ...run, refined: true }], [`${path}/refine`, { ...run, seen: null }]]);
  expect(row().queryByRole("combobox")).toBeNull();
  await refreshCatalog(made, catalog());
  const cli = await row().findByRole("combobox", { name: "Round CLI" });
  expect(cli).toHaveValue("");
  fireEvent.change(cli, { target: { value: "future" } });
  fireEvent.click(row().getByRole("button", { name: "Refine this run" }));
  await waitFor(() => expect(made.sent).toHaveLength(4));
  expect(made.sent.at(-1)).toEqual([`${path}/refine`, { ...run, seen: null, agent: { cli: "future", model: "z-first", effort: "" } }]);
});

it.each([422, 503])("keeps the chosen agent after a settings write returns %i", async (status) => {
  const made = service(doc({ runs: [record("nightly", { actions: agentButtons() })] }));
  made.settings = catalog();
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  const cli = await row.findByRole("combobox", { name: "Round CLI" });
  fireEvent.change(cli, { target: { value: "future" } });
  made.press = { status, body: { detail: "Invalid choice" } };
  fireEvent.change(screen.getByRole("combobox", { name: "Stop at" }), { target: { value: "pr" } });
  await screen.findByText(/Not saved:/);
  expect(cli).toHaveValue("future");
  expect(row.getByRole("button", { name: /^Round model:/ })).toHaveTextContent("z-first");
  expect(screen.getByRole("combobox", { name: "Stop at" })).toBeEnabled();
});

it("keeps compatible picks through Mark, checks the newest history and clears back to the lane", async () => {
  const history = { rounds: ["r1", "r2"] };
  const rounds = ["r1", "r2"].map((id) => round(id, { status: "plan_ready", stages: [stage("plan", 1, "done")] }));
  const made = service(doc({ rounds, runs: [
    record("nightly", { ...history, round: "r2", refined: true, refined_by: "loop", actions: agentButtons("Refine again") }),
  ] }));
  made.settings = catalog();
  setup({ setUp: true });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  const cli = await row.findByRole("combobox", { name: "Round CLI" });
  fireEvent.change(cli, { target: { value: "codex" } });
  const effort = row.getByRole("combobox", { name: "Round effort" });
  fireEvent.change(effort, { target: { value: "low" } });
  fireEvent.change(cli, { target: { value: "future" } });
  expect(row.getByRole("button", { name: /^Round model:/ })).toHaveTextContent("shared");
  expect(effort).toHaveValue("low");
  fireEvent.change(effort, { target: { value: "high" } });
  fireEvent.change(cli, { target: { value: "codex" } });
  expect(effort).toHaveValue("");
  made.answer = doc({ rounds, runs: [record("nightly", { ...history, actions: agentButtons() })] });
  await userEvent.click(row.getByRole("button", { name: "Mark as not refined" }));
  await userEvent.click(await row.findByRole("button", { name: "Refine this run" }));
  fireEvent.change(cli, { target: { value: "" } });
  expect(row.getAllByRole("combobox")).toHaveLength(1);
  await userEvent.click(await row.findByRole("button", { name: "Refine this run" }));
  const path = `/refinement/workflows/${WF}`;
  const run = { lane: "control-plane", run: "f-nightly" };
  expect(made.sent).toEqual([
    [`${path}/mark`, { ...run, refined: false }],
    [`${path}/refine`, { ...run, seen: "r2", agent: { cli: "codex", model: "shared", effort: "" } }],
    [`${path}/refine`, { ...run, seen: "r2" }],
  ]);
});

it("limits the picker to the service offer and disables it with Refine while keeping Mark enabled", async () => {
  const why = "This run's round is still being planned";
  const made = service(doc({ runs: [
    record("nightly", { actions: agentButtons("Refine again", why) }),
    record("legacy", { actions: buttons() }),
  ] }));
  made.settings = catalog();
  setup({ setUp: true, runs: ["nightly", "legacy", "unknown"].map((name) => makeLaneRun(name, name)) });
  const row = within(await screen.findByRole("listitem", { name: "nightly" }));
  expect(await row.findByRole("combobox", { name: "Round CLI" })).toBeDisabled();
  expect(row.getByRole("button", { name: "Refine again" })).toBeDisabled();
  expect(row.getByText(why)).toBeVisible();
  expect(row.getByRole("button", { name: "Mark as refined" })).toBeEnabled();
  for (const name of ["legacy", "unknown"]) {
    const other = within(screen.getByRole("listitem", { name }));
    expect(other.queryByRole("combobox")).toBeNull();
    expect(other.getByRole("button", { name: "Refine this run" })).toBeEnabled();
  }
  expect(made.sent).toEqual([]);
});

it("draws nothing that starts a job when Settings Plugins refuses workflow-refinement", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "", version: "", targets: [], refusal: "admins_only",
  });
  service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1", actions: buttons("Refine again") })],
    rounds: [round("r1", { status: "build_failed", actions: [action("retry_build", "Retry the build")] })],
  }));
  setup({ setUp: true });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  await within(nightly).findByText("Build failed");
  expect(within(nightly).getByRole("button", { name: "Mark as refined" })).toBeEnabled();
  expect(within(nightly).queryByRole("button", { name: /Refine|Retry/ })).toBeNull();
});

it("shows the empty state when a lane has no runs", async () => {
  setup({ runs: [] });
  expect(await screen.findByText("No runs in this lane yet.")).toBeInTheDocument();
});

it("shows not found when the workflow returns 404", async () => {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockRejectedValue(new DatasetRequestError("missing", 404));
  const { Wrapper } = liveWrapper();
  render(<WorkflowLaneView workflowId={WF} lane="control-plane" />, { wrapper: Wrapper });
  expect(await screen.findByText("This workflow was not found.")).toBeInTheDocument();
});

it("keeps runs with no status when the service does not answer, and reads again on Retry", async () => {
  const made = service({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  setup({ setUp: true });
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
  expect(within(nightly).queryByText(/End report missing/)).not.toBeInTheDocument();
  expect(within(nightly).queryByRole("button")).not.toBeInTheDocument();

  made.answer = doc({ runs: [record("nightly")] });
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await within(nightly).findByText("Waiting")).toBeInTheDocument();
});

it("keeps what it showed when a later refinement re-read fails on level 3", async () => {
  const made = service(doc({ runs: [record("nightly")] }));
  setup({ setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("Waiting")).toBeInTheDocument();

  made.answer = { status: 503, body: {} };
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  expect(within(nightly).getByText("Waiting")).toBeInTheDocument();
});

it("says nothing about missing reports when the service holds no records for the workflow", async () => {
  service(doc({ workflows: [], lanes: [] }));
  setup({ setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  expect(within(nightly).queryByText(/End report missing/)).not.toBeInTheDocument();
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
});

it.each([
  ["Lane off", { on: false }, {}],
  ["Being saved", {}, { finished: false }],
  ["Before loop · skipped", {}, { refined: true, refined_by: "start" }],
  ["Importing the run's traces", {}, { importing_since: ago(3), finished: true }],
])("shows %s for a run without a round that says so", async (words, laneOver, runOver) => {
  service(doc({ lanes: [laneRecord("control-plane", laneOver)], runs: [record("nightly", runOver)] }));
  setup({ setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText(words)).toBeInTheDocument();
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
});

it("says since when a run has been importing, and when one was marked done", async () => {
  service(doc({
    runs: [
      record("nightly", { importing_since: ago(3) }),
      record("hand", { refined: true, refined_by: "user", refined_at: ago(300) }),
    ],
  }));
  setup({ setUp: true, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "hand")] });
  expect(await within(await screen.findByRole("listitem", { name: "nightly" })).findByText("since 3m ago")).toBeInTheDocument();
  const hand = screen.getByRole("listitem", { name: "hand" });
  expect(within(hand).getByText("Marked done")).toBeInTheDocument();
  expect(within(hand).getByText("5h ago")).toBeInTheDocument();
});

it.each([
  ["starting", "Round starting", "text-accent"],
  ["plan_queued", "Plan queued", "text-accent"],
  ["planning", "Planning", "text-accent"],
  ["plan_ready", "Plan ready for review", "text-warn"],
  ["plan_in_master", "Plan done · in the master plan", "text-ok"],
  ["build_queued", "Build queued", "text-accent"],
  ["building", "Building", "text-accent"],
  ["pr_opening", "PR status unconfirmed", "text-accent"],
  ["pr_opened", "PR opened", "text-ok"],
  ["built", "Built", "text-ok"],
  ["plan_failed", "Plan failed", "text-err"],
  ["build_failed", "Build failed", "text-err"],
  ["pr_failed", "PR failed", "text-err"],
  ["a_new_status", "a_new_status", "text-muted"],
])("words a %s round as %s", async (status, words, tone) => {
  service(doc(refinedBy(status, { stages: [] })));
  setup({ setUp: true });
  const chip = await within(await screen.findByRole("listitem", { name: "nightly" })).findByText(words);
  expect(chip).toHaveClass(tone);
});

it("labels pr_opening and running pull_request unconfirmed on a lane run", async () => {
  service(doc({
    runs: [record("nightly", { refined: true, refined_by: "loop", rounds: ["r1"], round: "r1" })],
    rounds: [round("r1", {
      status: "pr_opening",
      stages: [stage("plan", 1, "done", undefined, ago(10)), stage("build", 2, "done", undefined, ago(5)), stage("pull_request", 3, "running")],
    })],
  }));
  setup({ setUp: true });
  const row = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(row).findByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(within(row).getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(row).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

it("shows why a round failed, folds earlier rounds, renders board errors, shows all-zero grade tables, and hides absent reads", async () => {
  service(doc({
    runs: [
      record("nightly", {
        refined: true,
        refined_by: "loop",
        board: { code: "unread", summary: "Its board could not be read." },
        outcomes: {
          counts: tally({ outcome: 2, finding: 5 }),
          seats: [{ seat: "builder", models: ["made-up-model"], pr_rounds: 1, ...tally({ outcome: 2, finding: 5 }) }],
        },
        rounds: ["r1", "r2"],
        round: "r2",
      }),
      record("quiet", { outcomes: { counts: tally(), seats: [] } }),
      record("ungraded", { outcomes: null, board: null }),
    ],
    rounds: [
      round("r1", { status: "plan_failed", created_at: ago(90), failure: { code: "plan_failed", summary: "Planning failed." } }),
      round("r2", { status: "build_failed", retry_of: "r1", failure: { code: "build_failed", summary: "The build failed." } }),
    ],
  }));
  setup({
    setUp: true,
    runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "quiet"), makeLaneRun("r-3", "ungraded")],
  });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("The build failed.")).toBeInTheDocument();
  expect(within(nightly).getByText("tried again after a failed round")).toBeInTheDocument();
  expect(within(nightly).getByText("Its board could not be read.")).toBeInTheDocument();
  const seat = within(nightly).getByRole("row", { name: /builder/ });
  expect(within(seat).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(
    ["builder", "made-up-model", "2", "1", "0", "5", "0", "0", "0", "0"],
  );
  const earlier = within(nightly).getByText("1 earlier round").closest("details") as HTMLElement;
  expect(earlier).not.toHaveAttribute("open");
  expect(within(earlier).getByText("Planning failed.")).toBeInTheDocument();

  const quiet = screen.getByRole("listitem", { name: "quiet" });
  const quietSummary = within(quiet).getByText("0 graded events");
  const quietDetails = quietSummary.closest("details") as HTMLElement;
  expect(quietDetails).not.toHaveAttribute("open");
  await userEvent.click(quietSummary);
  expect(quietDetails).toHaveAttribute("open");
  const quietTable = within(quiet).getByRole("table");
  expect(within(quietTable).getAllByRole("columnheader").map((header) => header.textContent)).toEqual([
    "Seat", "Model", "PRs merged", "Rounds on them", "Review rounds", "Findings", "Reopens", "Regressions", "Mistakes", "Calls struck",
  ]);
  expect(within(quietTable).getAllByRole("row")).toHaveLength(1);

  const ungraded = screen.getByRole("listitem", { name: "ungraded" });
  expect(within(ungraded).queryByText(/graded event/)).not.toBeInTheDocument();
  expect(within(ungraded).queryByRole("table")).not.toBeInTheDocument();
  expect(within(ungraded).getAllByRole("group")).toEqual([within(ungraded).getByText("Usage").closest("details")]);
});

it("shows the safe unread board message until a later read recovers to redacted counts", async () => {
  const unreadSummary = "Its board could not be read, or the database has no rows of this run.";
  const made = service(doc({
    runs: [record("nightly", { board: { code: "unread", summary: unreadSummary }, outcomes: null })],
  }));
  setup({ setUp: true });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText(unreadSummary)).toBeInTheDocument();
  expect(within(nightly).queryByText(/graded event/)).not.toBeInTheDocument();
  expect(within(nightly).queryByRole("table")).not.toBeInTheDocument();

  made.answer = doc({
    runs: [
      record("nightly", {
        board: null,
        outcomes: {
          counts: tally({ outcome: 1, finding: 2 }),
          seats: [{ seat: "other", models: [], pr_rounds: 1, ...tally({ outcome: 1, finding: 2 }) }],
        },
      }),
    ],
  });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));

  expect(await within(nightly).findByText("1 PR merged · 2 findings")).toBeInTheDocument();
  expect(within(nightly).queryByText(unreadSummary)).not.toBeInTheDocument();
  await userEvent.click(within(nightly).getByText("1 PR merged · 2 findings"));
  const row = within(nightly).getByRole("row", { name: /other/ });
  expect(within(row).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(
    ["other", "—", "1", "1", "0", "2", "0", "0", "0", "0"],
  );
  expect(within(nightly).queryByText(/Board copy of/)).not.toBeInTheDocument();
});

it("keeps each lane's own grades when two lanes share a run folder and lets shared readers view them", async () => {
  service(doc({
    lanes: [laneRecord("control-plane"), laneRecord("ios")],
    runs: [
      record("nightly", { outcomes: { counts: tally(), seats: [] } }),
      record("nightly", {
        lane: "ios",
        outcomes: {
          counts: tally({ outcome: 3 }),
          seats: [{ seat: "builder", models: ["made-up-model"], pr_rounds: 2, ...tally({ outcome: 3 }) }],
        },
      }),
      record("counted", {
        outcomes: {
          counts: tally({ finding: 1 }),
          seats: [{ seat: "agent1", models: [], pr_rounds: 0, ...tally({ finding: 1 }) }],
        },
      }),
    ],
  }));
  setup({
    setUp: true,
    owner: "someone-else",
    lane: "control-plane",
    runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "counted")],
  });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("0 graded events")).toBeInTheDocument();
  expect(within(nightly).queryByText(/3 PRs merged/)).not.toBeInTheDocument();
  const countedRow = screen.getByRole("listitem", { name: "counted" });
  expect(within(countedRow).getByText("1 finding")).toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
});

it("gives a run its own lane's record when two lanes share its name", async () => {
  service(doc({
    lanes: [laneRecord("control-plane"), laneRecord("ios")],
    runs: [
      record("nightly", { finished: false }),
      record("nightly", { lane: "ios", refined: true, refined_by: "start" }),
    ],
  }));
  setup({ setUp: true, lane: "control-plane" });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("Being saved")).toBeInTheDocument();
  expect(within(nightly).queryByText("Before loop · skipped")).not.toBeInTheDocument();
});

it("sends a true unsent run folder and seen round, guards double clicks, shows wait message and re-enables, and checks PR retry billing", async () => {
  const made = service(doc({
    runs: [
      record("nightly", { refined: true, refined_by: "loop", rounds: ["r1"], round: "r1", actions: buttons("Refine again") }),
    ],
    rounds: [
      round("r1", { status: "pr_failed", actions: [action("retry_pull_request", "Retry the pull request")] }),
    ],
  }));
  setup({
    setUp: true,
    runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "unsent")],
  });

  const unsent = await screen.findByRole("listitem", { name: "unsent" });
  expect(await within(unsent).findByRole("button", { name: "Send end report" })).toBeInTheDocument();
  expect(within(unsent).queryByRole("button", { name: /^Mark/ })).not.toBeInTheDocument();

  let answer!: (held: Answer) => void;
  made.press = new Promise<Answer>((done) => { answer = done; });
  await userEvent.click(within(unsent).getByRole("button", { name: "Refine this run" }));
  const sending = within(unsent).getByRole("button", { name: "Sending…" });
  expect(sending).toBeDisabled();
  await userEvent.click(sending);

  const nightly = screen.getByRole("listitem", { name: "nightly" });
  expect(within(nightly).getByText("Opening the pull request runs on a new machine. Its time is charged to your balance. No model runs.")).toBeInTheDocument();
  await userEvent.click(within(nightly).getByRole("button", { name: "Refine again" }));
  expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/refine`, { lane: "control-plane", run: "f-unsent", seen: null }],
    [`/refinement/workflows/${WF}/refine`, { lane: "control-plane", run: "f-nightly", seen: "r1" }],
  ]);

  made.answer = doc({
    runs: [record("unsent", { waiting: { code: "not_started_yet", summary: "The round has not started yet." }, actions: buttons() })],
  });
  act(() => answer(made.answer));
  expect(await within(unsent).findByText("The round has not started yet.")).toBeInTheDocument();
  expect(within(unsent).getByRole("button", { name: "Refine this run" })).toBeEnabled();
});

it.each([
  [false, "Mark as refined", true],
  [true, "Mark as not refined", false],
])("marks a run whose refined is %s with %s and sends refined=%s", async (refined, name, sent) => {
  const made = service(doc({ runs: [record("nightly", { refined, actions: buttons() })] }));
  setup({ setUp: true, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "unsent")] });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(screen.getByRole("listitem", { name: "unsent" })).findByRole("button", { name: "Send end report" })).toBeInTheDocument();
  expect(within(screen.getByRole("listitem", { name: "unsent" })).queryByRole("button", { name: /^Mark/ })).not.toBeInTheDocument();
  await userEvent.click(within(nightly).getByRole("button", { name }));
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/mark`, { lane: "control-plane", run: "f-nightly", refined: sent }]]);
});

it("deduplicates disabled reasons and distinguishes saving refine from enabled mark, plus PR retry", async () => {
  const taken = "A round is already starting from this run";
  const made = service(doc({
    runs: [
      record("nightly", {
        actions: [
          action("refine", "Refine again", { enabled: false, why_not: taken }),
          action("mark_refined", "Refined", { enabled: false, why_not: taken }),
        ],
      }),
      record("saving", {
        finished: false,
        actions: [
          action("refine", "Refine this run", { enabled: false, why_not: "This run is still being saved" }),
          action("mark_refined", "Refined"),
        ],
      }),
      record("done", { refined: true, actions: buttons(), rounds: ["r1"], round: "r1" }),
    ],
    rounds: [
      round("r1", { status: "pr_failed", actions: [action("retry_pull_request", "Retry the pull request")] }),
    ],
  }));
  setup({
    setUp: true,
    runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "saving"), makeLaneRun("r-3", "done")],
  });

  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByRole("button", { name: "Refine again" })).toBeDisabled();
  expect(within(nightly).getByRole("button", { name: "Mark as refined" })).toBeDisabled();
  expect(within(nightly).getAllByText(taken)).toHaveLength(1);

  const saving = screen.getByRole("listitem", { name: "saving" });
  expect(within(saving).getByRole("button", { name: "Refine this run" })).toBeDisabled();
  expect(within(saving).getByRole("button", { name: "Mark as refined" })).toBeEnabled();
  expect(within(saving).getByText("This run is still being saved")).toBeInTheDocument();

  const doneRow = screen.getByRole("listitem", { name: "done" });
  await userEvent.click(within(doneRow).getByRole("button", { name: "Retry the pull request" }));
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/rounds/r1/pull-request/retry`, undefined]]);
});

it.each([
  ["someone the workflow is shared with", "someone-else", buttons()],
  ["an owner whose records offer none", USER, []],
])("offers no run actions to %s and reserves Logs for the owner", async (_who, owner, actions) => {
  service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1", actions })],
    rounds: [round("r1", { status: "build_failed", actions: owner === USER ? [] : [action("retry_build", "Retry the build")] })],
  }));
  setup({ owner, setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  expect(await within(nightly).findByText("Build failed")).toBeInTheDocument();
  expect(within(nightly).queryAllByRole("button").map((button) => button.textContent)).toEqual(owner === USER ? ["Logs"] : []);
});

const NO_ANSWER = "No answer came back, so this may already be under way.";

it.each([
  [409, "a round is starting from this run", "A round is starting from this run"],
  [422, "the newer round is there", "The newer round is there"],
  [503, "Refinement is unavailable. Try again later.", NO_ANSWER],
  [503, "Refinement is unavailable, so nothing was sent. Try again later.", "Refinement is unavailable, so nothing was sent. Try again later."],
  [502, "API is unavailable", NO_ANSWER],
  [0, "", NO_ANSWER],
  [404, "Run not found", "This run was not found."],
])("handles a %s response to a run action on level 3 and re-reads once", async (status, detail, said) => {
  const made = service(doc({ runs: [record("nightly", { actions: buttons() })] }));
  made.press = { status, body: { detail } };
  setup({ setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  const reads = made.calls.length;
  await userEvent.click(await within(nightly).findByRole("button", { name: "Refine this run" }));
  expect((await within(nightly).findByRole("alert")).textContent).toBe(said);
  await waitFor(() => expect(made.calls).toHaveLength(reads + 1));
  expect(made.sent).toHaveLength(1);
});

it.each([
  [false, false, "No repository is linked."],
  [false, true, "The linked repository can't be reached."],
  [true, false, "The linked repository can't be reached."],
])("words an unusable repository on both waiting runs and failed rounds with lane %s and workflow %s links", async (linked, workflowLinked, words) => {
  const unreachable = { code: "repository", summary: "The linked repository can't be reached." };
  service(doc({
    runs: [
      record("nightly", { waiting: unreachable }),
      record("built", { rounds: ["r1"], round: "r1" }),
    ],
    rounds: [round("r1", { status: "build_failed", failure: unreachable })],
  }));
  setup({ setUp: true, linked, workflowLinked, runs: [makeLaneRun("r-1", "nightly"), makeLaneRun("r-2", "built")] });
  expect(await within(await screen.findByRole("listitem", { name: "nightly" })).findByText(words)).toBeInTheDocument();
  expect(within(screen.getByRole("listitem", { name: "built" })).getByText(words)).toBeInTheDocument();
});

it("links only rounds whose planner has started to their plan", async () => {
  const at = (plan: string) => [stage("plan", 1, plan), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")];
  service(doc({
    runs: [record("nightly", { refined: true, refined_by: "loop", rounds: ["r1", "r2", "r3"], round: "r3" })],
    rounds: [
      round("r1", { status: "plan_failed", stages: at("failed"), created_at: ago(90) }),
      round("r2", { status: "plan_queued", stages: at("waiting"), created_at: ago(60) }),
      round("r3", { status: "planning", stages: at("running"), created_at: ago(30) }),
    ],
  }));
  setup({ setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  const links = await within(nightly).findAllByRole("link", { name: "Open the plan" });
  expect(links.map((link) => link.getAttribute("href"))).toEqual([
    `/tasks/workflows/${WF}/rounds/r3`,
    `/tasks/workflows/${WF}/rounds/r1`,
  ]);
});

it("gives a shared reader statuses and counts with no run buttons even if plugins allows launching", async () => {
  const switched = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "", version: "", targets: [], refusal: null,
  });
  service(doc(refinedBy("pr_opened")));
  setup({ owner: "someone-else", setUp: true });
  expect(await within(await screen.findByRole("listitem", { name: "nightly" })).findByText("PR opened")).toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  await waitFor(() => expect(switched).toHaveResolved());
});

it.each([
  ["Mark as refined", "This run was not found."],
  ["Retry the build", "This round was not found."],
])("after a 404 to %s on level 3 says what was not found", async (name, said) => {
  const made = service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1", actions: buttons() })],
    rounds: [round("r1", { status: "build_failed", actions: [action("retry_build", "Retry the build")] })],
  }));
  made.press = { status: 404, body: { detail: "Workflow not found" } };
  setup({ setUp: true });
  const nightly = await screen.findByRole("listitem", { name: "nightly" });
  await userEvent.click(await within(nightly).findByRole("button", { name }));
  expect(await within(nightly).findByRole("alert")).toHaveTextContent(said);
});

it("offers a failed or unstarted build's button only when it can be pressed, with what it does", async () => {
  const again = "The approved plan is built again from the start.";
  const retry = action("retry_build", "Retry the build", { note: { code: "builds_again", summary: again } });
  const made = service(doc({
    runs: [
      record("failed", { rounds: ["r1"], round: "r1" }),
      record("running", { rounds: ["r2"], round: "r2" }),
      record("unstarted", { rounds: ["r3"], round: "r3" }),
    ],
    rounds: [
      round("r1", { status: "build_failed", actions: [retry] }),
      round("r2", { status: "building", actions: [action("retry_build", "Retry the build", { enabled: false, why_not: "This plan is still being built" })] }),
      round("r3", { status: "build_queued", actions: [action("retry_build", "Start the build")] }),
    ],
  }));
  setup({
    setUp: true,
    runs: [makeLaneRun("r-1", "failed"), makeLaneRun("r-2", "running"), makeLaneRun("r-3", "unstarted")],
  });
  const failed = await screen.findByRole("listitem", { name: "failed" });
  expect(await within(failed).findByText(again)).toBeInTheDocument();
  const running = within(screen.getByRole("listitem", { name: "running" }));
  expect(running.getByRole("button")).toHaveAccessibleName("Logs");
  const unstarted = screen.getByRole("listitem", { name: "unstarted" });
  expect(within(unstarted).getByRole("button", { name: "Start the build" })).toBeEnabled();
  expect(within(unstarted).queryByText(again)).not.toBeInTheDocument();
  await userEvent.click(within(failed).getByRole("button", { name: "Retry the build" }));
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/rounds/r1/build/retry`, undefined]]);
});

it("draws its owner's buttons once an admin lets them in from another tab", async () => {
  const options = { plugin: "", version: "", targets: [] };
  const asked = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ ...options, refusal: "off" });
  service(doc({ runs: [record("nightly", { actions: buttons() })] }));
  live.cards = [];
  const { rendered } = setup({ setUp: true });
  await screen.findByRole("listitem", { name: "nightly" });
  await waitFor(() => expect(asked).toHaveResolved());
  expect(screen.queryByRole("button", { name: "Refine this run" })).toBeNull();

  asked.mockResolvedValue({ ...options, refusal: null });
  live.cards = [{ plugin: "workflow-refinement", launch: "everyone" }];
  rendered.rerender(<WorkflowLaneView workflowId={WF} lane="control-plane" />);

  expect(await screen.findByRole("button", { name: "Refine this run" })).toBeEnabled();
});

it("mounts editable Loop settings, lane Target, and Database on level 3 before switch-on", async () => {
  const made = service();
  made.databaseConnections = [];
  setup({ lane: "control-plane", setUp: false });

  const card = await screen.findByRole("region", { name: "Loop settings for control-plane" });
  const details = card.querySelector("details")!;
  const summary = card.querySelector("summary")!;
  expect(details).not.toHaveAttribute("open");
  expect(within(summary).getByRole("status")).toHaveTextContent(
    "Refinement is not switched on yet. Edits are saved and apply automatically when it is.",
  );
  fireEvent.click(summary);
  expect(within(within(card).getByRole("group", { name: "Target" })).getByText("None linked for this lane.")).toBeInTheDocument();
  expect(await within(within(card).getByRole("group", { name: "Database" })).findByRole("button", { name: "Connect one for this lane" })).toBeInTheDocument();
  const brief = within(within(card).getByRole("group", { name: "Brief" })).getByRole("textbox");
  expect(brief).toHaveAttribute("placeholder", "Default");
  expect(brief).not.toHaveAttribute("readonly");
  fireEvent.change(brief, { target: { value: "Lane staged brief" } });
  await waitFor(() =>
    expect(made.sent).toContainEqual([`/refinement/workflows/${WF}/staged-settings/brief`, { value: "Lane staged brief", lane: "control-plane" }]),
  );
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
});

it("passes exact escaped lane scope to Loop settings on level 3 while inheriting the workflow repository", async () => {
  const made = service();
  setup({ lane: "a%20b", setUp: true, workflowLinked: true, linked: false });

  const card = await screen.findByRole("region", { name: "Loop settings for a%20b" });
  expect(within(within(card).getByRole("group", { name: "Target" })).getByText("acme/skills · whole repository")).toBeInTheDocument();
  await waitFor(() => expect(made.calls).toContain(`/refinement/workflows/${WF}/settings?lane=a%2520b`));
  expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
});

it("lets the owner delete the lane from its header and returns to the workflow", async () => {
  const made = service(doc({
    lanes: [laneRecord("control-plane"), laneRecord("ios")],
    ...refinedBy("building"),
  }));
  const { fetchRuns, client } = setup({ setUp: true, linked: true });
  const wfWideRunsKey = runsApi.workflowKeys.runs(USER, WF);
  const otherRun = makeLaneRun("r-other", "other-nightly", { lane: "ios" });
  const deletedRun = makeLaneRun("r-1", "nightly", { lane: "control-plane" });
  const deletedSettingsKey = [...refinementKeys.settings(USER, WF), "control-plane"];
  const deletedCredsKey = [...refinementKeys.credentials(USER, WF), "control-plane"];
  const dbKey = refinementKeys.database(USER, WF);
  const deletedRoundKey = refinementKeys.round(USER, WF, "r1");
  const masterRoundKey = refinementKeys.round(USER, WF, "master-1");
  const evalFormKey = refinementKeys.evalForm(USER, WF, "r1");
  const masterEvalFormKey = refinementKeys.evalForm(USER, WF, "master-1");
  client.setQueryData(wfWideRunsKey, {
    pages: [{ runs: [deletedRun, otherRun], readAt: 100 }],
    pageParams: [undefined],
  });
  client.setQueryData(deletedRoundKey, { id: "r1", lane: "control-plane" });
  client.setQueryData(masterRoundKey, { id: "master-1", lane: null, sources: [{ lane: "control-plane", run: "f-nightly", round: "r1" }] });
  client.setQueryData(evalFormKey, { source: { repository: null, commit: null } });
  client.setQueryData(masterEvalFormKey, { source: { repository: null, commit: null } });

  expect(await screen.findByRole("heading", { name: "control-plane" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Settings" })).toBeInTheDocument();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  client.setQueryData(dbKey, {
    is_set: true,
    connections: [
      { lane: "control-plane", host: "lane.db", port: 5432, database: "l", login: "u", tailnet_id: null, ca_certificate: null },
    ],
  });
  const callsBeforeDelete = made.calls.length;

  await userEvent.click(screen.getByRole("button", { name: "Actions for lane control-plane" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  expect(screen.getByText(/Delete lane "control-plane"\?/)).toBeInTheDocument();
  expect(screen.getByText(/active refinement jobs for this lane are stopped now \(their service records are removed about an hour after stopping\)/)).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));

  await waitFor(() => expect(made.deleted).toEqual([`/api/ge/workflows/${WF}/lanes?lane=control-plane`]));
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));
  expect(screen.getByText("Deleting…")).toBeInTheDocument();
  expect(fetchRuns).toHaveBeenCalledTimes(1);
  expect(made.calls.length).toBe(callsBeforeDelete);
  expect(client.getQueryData(runsApi.workflowKeys.lanes(USER, WF))).toBeUndefined();
  expect(client.getQueryData(runsApi.workflowKeys.runs(USER, WF, "control-plane"))).toBeUndefined();
  expect(client.getQueryData(wfWideRunsKey)).toBeUndefined();
  expect(client.getQueryData(tracesApi.traceKeys.folder(USER, WF))).toBeUndefined();
  expect(client.getQueryData(refinementKeys.workflow(USER, WF))).toBeUndefined();
  expect(client.getQueryData(dbKey)).toBeUndefined();
  expect(client.getQueryData(deletedSettingsKey)).toBeUndefined();
  expect(client.getQueryData(deletedCredsKey)).toBeUndefined();
  expect(client.getQueryData(deletedRoundKey)).toBeUndefined();
  expect(client.getQueryData(masterRoundKey)).toBeUndefined();
  expect(client.getQueryData(evalFormKey)).toBeUndefined();
  expect(client.getQueryData(masterEvalFormKey)).toBeUndefined();
});

it("hides the lane delete menu from a shared reader on the lane page", async () => {
  service();
  setup({ owner: "someone-else", setUp: true });
  expect(await screen.findByRole("heading", { name: "control-plane" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Actions for lane control-plane" })).toBeNull();
});

it("lets an owner delete a lane on a refinement-off lane page", async () => {
  const made = service();
  setup({ setUp: false });
  expect(await screen.findByRole("heading", { name: "control-plane" })).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Actions for lane control-plane" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  expect(screen.getByText('Delete lane "control-plane"? Its runs and the traces saved for them are deleted now, and its saved lane repository link, database connection and credential overrides are removed. Uploaded trace groups, workflow settings and admin-collected sessions stay. Pull requests and branches stay in your repository.')).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));
  await waitFor(() => expect(made.deleted).toEqual([`/api/ge/workflows/${WF}/lanes?lane=control-plane`]));
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));
});

it("disables mounted lane content actions while lane deletion is pending and restores them on refusal", async () => {
  const made = service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1", actions: buttons("Refine again") })],
    rounds: [round("r1", { status: "build_failed", actions: [action("retry_build", "Retry the build")] })],
  }));
  made.settings = catalog();
  let finishDelete!: (response: Response) => void;
  const origFetch = globalThis.fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).includes("/lanes?lane=") && init?.method === "DELETE") {
      return new Promise<Response>((resolve) => { finishDelete = resolve; });
    }
    return origFetch(input, init);
  }));
  const firstPage = [
    makeLaneRun("r-open", "live-run", { ended_at: null }),
    makeLaneRun("r-1", "nightly"),
    ...Array.from({ length: 48 }, (_, index) => makeLaneRun(`r-pad-${index}`, `pad-${index}`)),
  ];
  setup({ setUp: true, runs: firstPage });

  const openRow = await screen.findByRole("listitem", { name: "live-run" });
  const endedRow = screen.getByRole("listitem", { name: "nightly" });
  const endRun = within(openRow).getByRole("button", { name: "End run" });
  const refine = await within(endedRow).findByRole("button", { name: "Refine again" });
  const mark = within(endedRow).getByRole("button", { name: "Mark as refined" });
  const retryBuild = within(endedRow).getByRole("button", { name: "Retry the build" });
  const showMore = screen.getByRole("button", { name: "Show more" });
  const stopAt = screen.getByRole("combobox", { name: "Stop at" });
  const settings = screen.getByRole("link", { name: "Settings" });

  await userEvent.click(screen.getByRole("button", { name: "Actions for lane control-plane" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  await userEvent.click(screen.getByRole("button", { name: "Delete" }));

  expect(await screen.findByText("Deleting…")).toBeInTheDocument();
  expect(settings).toHaveAttribute("aria-disabled", "true");
  expect(endRun).toBeDisabled();
  expect(refine).toBeDisabled();
  expect(mark).toBeDisabled();
  expect(retryBuild).toBeDisabled();
  expect(within(endedRow).queryByText("Logs")).toBeNull();
  expect(showMore).toBeDisabled();
  expect(stopAt).toBeDisabled();

  finishDelete(Response.json({ detail: "This lane is being deleted. Try again once cleanup finishes." }, { status: 409 }));
  expect(await screen.findByRole("alert")).toHaveTextContent("This lane is being deleted. Try again once cleanup finishes.");
  expect(settings).not.toHaveAttribute("aria-disabled", "true");
  expect(endRun).toBeEnabled();
  expect(refine).toBeEnabled();
  expect(mark).toBeEnabled();
  expect(retryBuild).toBeEnabled();
  expect(within(endedRow).getByRole("button", { name: "Logs" })).toBeEnabled();
  expect(showMore).toBeEnabled();
  expect(stopAt).toBeEnabled();
});
