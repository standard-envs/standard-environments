import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as plugins from "@/data/plugin-settings-client";
import { DatasetRequestError } from "@/data/dataset-client";
import { refinementKeys } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, FakeSource, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { keyRefusal } from "@/lib/zero-revocation-gate";

import { ReasonLine } from "@/app/(app)/tasks/workflows/[workflowId]/rounds/[roundId]/plan-actions";
import { WorkflowPageView } from "@/app/(app)/tasks/workflows/[workflowId]/workflow-page";

import { AgentTraces } from "./agent-traces";
import { Failure, useWorkflowRecords } from "./workflow-refinement";
import { hideable } from "./workflow-lane-controls";
import { CREDIT_REFUSAL, expectUsageLink } from "@/components/credit-refusal.test-support";

// A build with the Usage section, as the hosted one has.
vi.mock("@/app/(app)/settings/settings-extensions", () => ({
  EXTRA_SETTINGS_SECTIONS: [{ id: "usage", label: "Usage", audience: "all" }],
}));

const USER = identityStore.PRESETS.contributor.userId;
const FIRST = "f0000000-0000-4000-8000-000000000001";
const SECOND = "f0000000-0000-4000-8000-000000000002";

/** A lane's record, with the two buttons the service gives a lane's owner. */
function lane(name: string, over: Record<string, unknown> = {}) {
  const takes = (field: string, type: string, choices: string[] | null) => [{ name: field, type, choices, required: true }];
  return {
    workflow: FIRST, name, on: false, grouping: "off", status: "off", runs: 12, open: 3, next_run: null, latest: null,
    actions: [
      { id: "switch", label: "On", enabled: true, why_not: null, input: takes("on", "boolean", null) },
      { id: "group", label: "Grouping", enabled: true, why_not: null, input: takes("group", "choice", ["on", "review", "off"]) },
    ],
    ...over,
  };
}

/** A workflow's record. */
function workflow(over: Record<string, unknown> = {}) {
  return {
    id: FIRST, name: "Refactors", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 0, runs: 12, open: 0,
    master_due: false, hide_off: false, group: null, actions: [], ...over,
  };
}

/** A run's record, as far as the list reads one. The service names it by the run's folder, not the run's name. */
function record(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: FIRST, lane: "mac", name: `f-${name}`, importing_since: null, waiting: null, round: null, rounds: [], finished: true,
    trace_files: 0, refined: false, refined_by: null, refined_at: null, outcomes: null, board: null, actions: [], ...over,
  };
}

/** A lane's round. */
function round(id: string, over: Record<string, unknown> = {}) {
  return {
    id, kind: "lane", run: null, group: null, sources: [], workflow: FIRST, lane: "mac", status: "planning",
    created_at: "2026-12-22T00:00:00Z", retry_of: null,
    agent: { cli: "claude", model: "made-up-model", effort: "high" }, stages: [], failure: null, actions: [], ...over,
  };
}

/** The app's run list row. */
function run(laneName: string, name: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: `r-${name}`, workflow_id: FIRST, lane: laneName, folder: `f-${name}`, name, source_url: null,
    started_at: "2026-12-22T00:00:00Z", last_event_at: "2026-12-22T00:02:00Z", ended_at: "2026-12-22T00:03:00Z",
    session_count: 1, step_count: 1, total_tokens: null, estimated_cost_usd: null, ...over,
  };
}

type Answer = { status?: number; body: unknown } | "no answer";

/** What the app's routes under /refinement answer, and each call made to them. */
interface Service {
  list: Answer | Promise<Answer>;
  /** A promise holds a read back until the test answers it. */
  one: Record<string, Answer | Promise<Answer>>;
  post: (path: string, body: unknown) => Answer | Promise<Answer>;
  calls: { method: string; path: string; body?: unknown }[];
}

/** Stand in for the app's API: the refinement routes only; any other fetch fails the test. */
function service(over: Partial<Service> = {}): Service {
  const made: Service = {
    list: { body: [{ format: 1, workflows: [], lanes: [] }] },
    one: {},
    post: () => ({ status: 500, body: null }),
    calls: [],
    ...over,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    const method = init?.method ?? "GET";
    const body = init?.body ? (JSON.parse(String(init.body)) as unknown) : undefined;
    made.calls.push({ method, path, body });
    if (method === "GET") {
      if (path.includes("/staged-settings")) {
        return new Response(JSON.stringify({ settings: [] }));
      }
      if (path.includes("/settings")) {
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      if (path.endsWith("/database")) {
        return new Response(JSON.stringify({ is_set: false, connections: null }));
      }
      if (path.includes("/credentials")) {
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      }
    }
    const id = path.split("/")[3];
    const answer: Answer = await (method === "POST" ? made.post(path, body)
      : id ? (made.one[id] ?? { body: { format: 1, workflows: [], lanes: [], runs: [], rounds: [] } })
      : made.list);
    if (answer === "no answer") throw new TypeError("Failed to fetch");
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return made;
}

/** Both the list and the one-workflow read answering with these records. */
function answering(records: { workflows?: unknown[]; lanes?: unknown[]; runs?: unknown[]; rounds?: unknown[] }, over: Partial<Service> = {}): Service {
  const full = { format: 1, workflows: [workflow()], lanes: [], runs: [], rounds: [], ...records };
  return service({
    list: { body: [{ format: 1, workflows: full.workflows, lanes: full.lanes }] },
    one: { [FIRST]: { body: full } },
    ...over,
  });
}

/** `answering`, with a press the service takes: it answers *after*, and so does every later read. */
function pressed(before: Parameters<typeof answering>[0], after: object): Service {
  const made = answering(before, {
    post: () => {
      made.one[FIRST] = { body: after };
      return { body: after };
    },
  });
  return made;
}

/** One folder per id, each with refinement set up unless told otherwise, and its lanes derived from *runs*. */
function folders(ids: string[] = [FIRST], { owner = USER, runs = [] as WorkflowRun[], setUp = true, refinement = { repository: null } as tracesApi.TraceFolderDetail["refinement"] } = {}) {
  const made = ids.map((folder_id, index) => ({
    folder_id, owner_id: owner, name: index === 0 ? "Refactors" : "Tests", created_at: "2026-12-04T10:00:00Z",
  }));
  const byLane = new Map<string, WorkflowRun[]>();
  for (const item of runs) {
    const list = byLane.get(item.lane) ?? [];
    list.push(item);
    byLane.set(item.lane, list);
  }
  const lanes = [...byLane.entries()].map(([name, list]) => ({
    name,
    runs: list.length,
    newest: list[0]!,
    has_open_run: list.some((each) => each.ended_at === null),
  }));
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue(made);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockImplementation(async (id) => ({
    ...made.find((each) => each.folder_id === id)!, groups: [], refinement: setUp ? refinement : null,
  }));
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockImplementation(async (id) => (id === FIRST ? lanes : []));
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockImplementation(async (id) => (id === FIRST ? runs : []));
}

/** Admit each stream as soon as the tab asks, including replacements after a folder change. */
function admitStreams() {
  vi.stubGlobal("EventSource", class extends FakeSource {
    /** Simulate the server answering after the client installs its listeners. */
    constructor(url: string) {
      super(url);
      queueMicrotask(() => { if (!this.closed) this.emit("ready"); });
    }
  });
}

/** Mount level 1 inside the tab's live stream (for delete and list-card checks). */
function renderSection() {
  admitStreams();
  const { Wrapper } = liveWrapper();
  return render(<AgentTraces />, { wrapper: Wrapper });
}

/** Mount level 2 inside the tab's live stream (where lane controls live). */
function renderWorkflow(id = FIRST) {
  const { Wrapper, client } = liveWrapper();
  return { ...render(<WorkflowPageView workflowId={id} />, { wrapper: Wrapper }), client };
}

/** The lane's row on level 2, once shown. */
async function laneSection(name: string) {
  return screen.findByRole("listitem", { name: `${name} lane` });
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

it("gives the owner an unticked On for a lane the service has no record of, and shows what turning it on answered", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const made = pressed({ workflows: [] }, {
    format: 1,
    workflows: [workflow({ lanes_on: 1, open: 1, status: "working" })],
    lanes: [lane("mac", { on: true, status: "waiting", runs: 1, open: 1 })],
    runs: [record("nightly", { importing_since: "2026-12-22T01:00:00Z" })],
    rounds: [],
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  const on = await within(mac).findByRole("checkbox", { name: "On" });
  expect(on).not.toBeChecked();

  await userEvent.click(on);

  await waitFor(() => expect(within(mac).getByRole("checkbox", { name: "On" })).toBeChecked());
  expect(made.calls.filter((call) => call.method === "POST")).toEqual([
    { method: "POST", path: `/refinement/workflows/${FIRST}/switch`, body: { lane: "mac", on: true } },
  ]);
  expect(within(mac).getByText("Waiting")).toBeInTheDocument();
  expect(within(mac).getByText("Working on nightly.")).toBeInTheDocument();
});

it("says once that refinement is unavailable, keeps the lanes, and calls no lane off", async () => {
  folders([FIRST, SECOND], { runs: [run("mac", "nightly")] });
  const made = service({
    list: { status: 503, body: { detail: "Refinement is unavailable. Try again later." } },
    one: { [FIRST]: { status: 503, body: { detail: "Refinement is unavailable. Try again later." } } },
  });

  renderWorkflow();

  const mac = await laneSection("mac");
  await waitFor(() => expect(screen.getAllByText("Refinement is unavailable. Try again later.")).toHaveLength(1));
  expect(within(mac).getByRole("link", { name: "mac" })).toBeInTheDocument();
  expect(within(mac).queryByText("Off")).not.toBeInTheDocument();
  expect(within(mac).queryByRole("checkbox")).not.toBeInTheDocument();
  expect(made.calls.filter((call) => call.path === `/refinement/workflows/${FIRST}`)).toHaveLength(1);
  expect(new Set(made.calls.map((call) => call.path))).toEqual(
    new Set([
      `/refinement/workflows/${FIRST}`,
      `/refinement/workflows/${FIRST}/refinements`,
      `/refinement/workflows/${FIRST}/settings`,
      `/refinement/workflows/${FIRST}/database`,
    ]),
  );
});

it("never calls the service where refinement is not set up", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")], setUp: false });
  const made = service();

  renderWorkflow();

  await laneSection("mac");
  expect(made.calls.every((call) => call.method === "GET")).toBe(true);
  expect(new Set(made.calls.map((call) => call.path))).toEqual(
    new Set([
      `/refinement/workflows/${FIRST}/database`,
      `/refinement/workflows/${FIRST}/staged-settings?all_lanes=true`,
      `/refinement/workflows/${FIRST}/credentials`,
    ]),
  );
});

it("reads the initial batch after the stream covers a change before admission", async () => {
  folders();
  const made = answering({ workflows: [workflow({ runs: 7 })] });
  const { Wrapper } = liveWrapper();
  render(<AgentTraces />, { wrapper: Wrapper });
  await screen.findByText("No runs yet.");
  made.list = { body: [{ format: 1, workflows: [workflow({ runs: 9 })], lanes: [] }] };
  await act(async () => markReady());
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows"]);
}, 950);

it.each(["before", "after"])("catches up when admission comes %s the deadline-released batch answers", async (when) => {
  folders();
  const batch = Promise.withResolvers<Answer>();
  const made = service({ list: batch.promise, one: { [FIRST]: detailCount(9) } });
  const { Wrapper } = liveWrapper();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  try {
    render(<AgentTraces />, { wrapper: Wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    expect(streamSubjects()).toContain(`refinement:${FIRST}`);
    expect(made.calls).toHaveLength(0);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows"]);
    if (when === "before") act(() => markReady());
    await act(async () => {
      batch.resolve({ body: [{ format: 1, workflows: [workflow({ runs: 7 })], lanes: [] }] });
      await vi.advanceTimersByTimeAsync(10);
    });
    if (when === "after") {
      expect(screen.getByText(/7 runs/)).toBeVisible();
      act(() => markReady());
    }
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(screen.getByText(/9 runs/)).toBeVisible();
    expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows", `/refinement/workflows/${FIRST}`]);
  } finally {
    vi.useRealTimers();
  }
}, 950);

it("does not replay a notice covered by the first batch", async () => {
  folders();
  const pending = Promise.withResolvers<void>();
  const fetchFolder = vi.mocked(tracesApi.fetchTraceFolder);
  const read = fetchFolder.getMockImplementation()!;
  fetchFolder.mockImplementation(async (id, signal) => {
    await pending.promise;
    return read(id, signal);
  });
  const made = answering({ workflows: [workflow({ runs: 9 })] });
  renderSection();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${FIRST}`), { timeout: 400 });
  act(() => emitChange([`refinement:${FIRST}`]));
  expect(made.calls).toHaveLength(0);
  await act(async () => pending.resolve());
  expect(await screen.findByText(/9 runs/)).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows"]);
}, 950);

it("recovers a failed batch on heartbeat after the initiating folder leaves", async () => {
  folders([FIRST, SECOND]);
  const all = await tracesApi.fetchTraceFolders();
  const pending = Promise.withResolvers<void>();
  const fetchFolder = vi.mocked(tracesApi.fetchTraceFolder);
  const read = fetchFolder.getMockImplementation()!;
  fetchFolder.mockImplementation(async (id, signal) => {
    if (id === SECOND) await pending.promise;
    return read(id, signal);
  });
  const made = service({ list: { status: 503, body: {} } });
  const { Wrapper, client } = liveWrapper();
  admitStreams();
  render(<AgentTraces />, { wrapper: Wrapper });
  await screen.findByText("Refinement is unavailable. Try again later.");
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all.slice(1));
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folders(USER) }); });
  await waitFor(() => expect(screen.queryByRole("listitem", { name: "Refactors" })).toBeNull());
  await act(async () => pending.resolve());
  await screen.findByText("No runs yet.");
  made.list = { body: [{ format: 1, workflows: [workflow({ id: SECOND, runs: 9 })], lanes: [] }] };
  act(() => FakeSource.instances.at(-1)!.emit("heartbeat"));
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
}, 950);

it.each([401, 403, 404])("stops listening to a folder after a %i refusal", async (status) => {
  folders();
  const pending = Promise.withResolvers<tracesApi.TraceFolderDetail>();
  vi.mocked(tracesApi.fetchTraceFolder).mockReturnValue(pending.promise);
  renderSection();
  const subject = `refinement:${FIRST}`;
  await waitFor(() => expect(streamSubjects()).toContain(subject), { timeout: 400 });
  await act(async () => pending.reject(new DatasetRequestError("Denied", status)));
  await waitFor(() => expect(streamSubjects()).not.toContain(subject), { timeout: 400 });
}, 950);

it.each(["delayed", "retried"])("catches a change while the second folder is %s", async (mode) => {
  folders([FIRST, SECOND]);
  const pending = Promise.withResolvers<void>();
  const fetchFolder = vi.mocked(tracesApi.fetchTraceFolder);
  const read = fetchFolder.getMockImplementation()!;
  let released = false;
  fetchFolder.mockImplementation(async (id, signal) => {
    if (id === SECOND && !released) {
      if (mode === "retried") throw new Error("Folder unavailable");
      await pending.promise;
    }
    return read(id, signal);
  });
  const second = workflow({ id: SECOND, name: "Tests", runs: 7 });
  const made = answering({ workflows: [workflow(), second] });
  made.one[SECOND] = { body: { format: 1, workflows: [{ ...second, runs: 9 }], lanes: [], rounds: [], runs: [] } };

  renderSection();
  await screen.findByText(/12 runs/);
  const row = within(screen.getByRole("listitem", { name: "Tests" }));
  const subject = `refinement:${SECOND}`;
  // The stream delivers a change only to a row that subscribed in time.
  expect(streamSubjects()).toContain(subject);
  act(() => emitChange([subject]));
  released = true;
  if (mode === "retried") await userEvent.click(await row.findByRole("button", { name: "Retry" }));
  else await act(async () => pending.resolve());

  expect(await row.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows", `/refinement/workflows/${SECOND}`]);
}, 950);

/** A detail answer for a workflow whose run count changed. */
function detailCount(runs: number): Answer {
  return { body: { format: 1, workflows: [workflow({ runs })], lanes: [], rounds: [], runs: [] } };
}

it.each([USER, "other"])("shows current activity for owner %s without loading rounds or traces", async (owner) => {
  folders([FIRST, SECOND], { owner });
  const made = answering({ workflows: [
    workflow({
      own: owner === USER, hide_off: true, status: "working", lanes: 4, lanes_on: 2, open: 3,
      active: [
        { kind: "lane", lane: "east", phase: "pr_opening" },
        { kind: "master", lane: null, phase: "master_due" },
        { kind: "lane", lane: "west", phase: "importing" },
        { kind: "custom", lane: "build", phase: "new_phase" },
      ],
      review: [{ kind: "lane", lane: "mac" }, { kind: "master", lane: null }],
    }),
    workflow({ id: SECOND, name: "Tests", own: owner === USER, lanes: undefined, open: undefined, active: [], review: [] }),
  ] });
  renderSection();
  expect(await screen.findByText("3 waiting for a round")).toHaveClass("rounded-full", "bg-warn-dim", "text-warn");
  await act(async () => markReady());
  const row = screen.getByRole("listitem", { name: "Refactors" });
  expect(row).toHaveTextContent("4 lanes total");
  expect(row).toHaveTextContent(/east\s*PR status unconfirmed.*master\s*Starts at the next wake.*west\s*Importing.*build\s*new_phase/);
  const phases = within(row).getByRole("list", { name: "Active phases" });
  expect(within(phases).getAllByRole("listitem").map((item) => item.textContent)).toEqual([
    "eastPR status unconfirmed", "masterStarts at the next wake", "westImporting", "buildnew_phase",
  ]);
  expect(row).toHaveTextContent("2 plans waiting for review: mac, master");
  const idle = within(screen.getByRole("listitem", { name: "Tests" })).getByText("Nothing running");
  expect(idle).toHaveClass("rounded-full", "bg-default", "text-muted");
  expect(idle).not.toHaveClass("border");
  expect(idle).not.toHaveClass("shadow-sm");
  expect(screen.getByRole("listitem", { name: "Tests" })).not.toHaveTextContent(/waiting for a round|lanes total/);
  expect(within(row).queryByRole("button", { name: "Setup" }) !== null).toBe(owner === USER);
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows"]);
  expect(runsApi.fetchWorkflowRuns).not.toHaveBeenCalled();
}, 950);

it("accepts a change before the batch answers and another during the first detail read", async () => {
  folders();
  const batch = Promise.withResolvers<Answer>();
  const late = Promise.withResolvers<Answer>();
  const made = service({ list: batch.promise, one: { [FIRST]: late.promise } });
  renderSection();
  await waitFor(() => expect(made.calls).toHaveLength(1));
  await act(async () => {
    markReady();
    emitChange([`refinement:${FIRST}`]);
    batch.resolve({ body: [{ format: 1, workflows: [workflow({ runs: 7 })], lanes: [] }] });
  });
  await waitFor(() => expect(made.calls).toHaveLength(2));
  made.one[FIRST] = detailCount(9);
  await act(async () => {
    emitChange([`refinement:${FIRST}`]);
    late.resolve(detailCount(8));
  });
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual([
    "/refinement/workflows", `/refinement/workflows/${FIRST}`, `/refinement/workflows/${FIRST}`,
  ]);
}, 950);

it("refreshes on readmission, a later change and reconnect, then recovers on heartbeat", async () => {
  folders();
  const made = answering({});
  renderSection();
  await screen.findByText("0 waiting for a round");
  const subject = `refinement:${FIRST}`;
  await act(async () => markReady());
  expect(made.calls).toHaveLength(1);
  made.one[FIRST] = detailCount(9);
  await act(async () => {
    markReady(streamSubjects().filter((name) => name !== subject));
    markReady();
  });
  await screen.findByText(/9 runs/, {}, { timeout: 400 });
  made.one[FIRST] = detailCount(10);
  act(() => emitChange([subject]));
  await screen.findByText(/10 runs/);
  made.one[FIRST] = { status: 503, body: {} };
  act(() => {
    FakeSource.instances.at(-1)!.onerror!();
    markReady();
  });
  await screen.findByText("Could not refresh refinement results.");
  expect(screen.getByText(/10 runs/)).toBeVisible();
  made.one[FIRST] = detailCount(11);
  act(() => FakeSource.instances.at(-1)!.emit("heartbeat"));
  expect(await screen.findByText(/11 runs/)).toBeVisible();
}, 950);

it.each([401, 403, 404])("keeps a %i hidden through a remount and 503 until an authorized detail", async (status) => {
  folders();
  const made = answering({});
  const { Wrapper, client } = liveWrapper();
  admitStreams();
  const view = render(<AgentTraces />, { wrapper: Wrapper });
  await screen.findByText(/12 runs/);
  made.one[FIRST] = { status, body: {} };
  /** Notify the same workflow across visits. */
  const change = () => emitChange([`refinement:${FIRST}`]);
  act(change);
  await waitFor(() => expect(screen.queryByText(/12 runs/)).toBeNull(), { timeout: 400 });
  view.rerender(<></>);
  made.list = { body: [{ format: 1, workflows: [workflow({ runs: 7 })], lanes: [] }] };
  made.one[FIRST] = { status: 503, body: {} };
  view.rerender(<AgentTraces />);
  await waitFor(() => expect(made.calls.filter((c) => c.path === "/refinement/workflows")).toHaveLength(2));
  act(change);
  await waitFor(() => expect(client.getQueryState(refinementKeys.workflow(USER, FIRST))?.error).toMatchObject({ status: 503 }));
  expect(screen.queryByText(/(7|12) runs/)).toBeNull();
  made.one[FIRST] = detailCount(9);
  act(change);
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
}, 950);

it.each([true, false])("uses the new batch on return when the detail matches a prior visit (starts %s)", async (starts) => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({
    plugin: "", version: "", targets: [], refusal: starts ? null : "admins_only",
  });
  folders();
  const made = answering({});
  const { Wrapper } = liveWrapper();
  admitStreams();
  const view = render(<AgentTraces />, { wrapper: Wrapper });
  await screen.findByText(/12 runs/);
  made.one[FIRST] = detailCount(9);
  act(() => emitChange([`refinement:${FIRST}`]));
  await screen.findByText(/9 runs/, {}, { timeout: 400 });
  await act(async () => view.rerender(<></>));
  made.list = { body: [{ format: 1, workflows: [workflow({ runs: 7 })], lanes: [] }] };
  view.rerender(<AgentTraces />);
  await screen.findByText(/7 runs/);
  act(() => emitChange([`refinement:${FIRST}`]));
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
}, 950);

it("keeps the concurrent detail when an older batch arrives last", async () => {
  folders([FIRST, SECOND]);
  const batch = Promise.withResolvers<Answer>();
  const made = service({ list: batch.promise, one: { [FIRST]: detailCount(9) } });
  /** Mount another reader on the workflow's signed key. */
  function Detail() {
    const one = useWorkflowRecords(FIRST, USER);
    return <output>{one.data?.workflow?.runs}</output>;
  }
  const { Wrapper } = liveWrapper();
  admitStreams();
  const view = render(<AgentTraces />, { wrapper: Wrapper });
  await waitFor(() => expect(made.calls).toHaveLength(1));
  view.rerender(<><AgentTraces /><Detail /></>);
  await screen.findByText("9");
  await act(async () => batch.resolve({ body: [{
    format: 1, workflows: [workflow({ runs: 7 }), workflow({ id: SECOND, name: "Tests", runs: 14 })], lanes: [],
  }] }));
  // The sibling appears when the late batch has rendered.
  await screen.findByText(/14 runs/);
  const row = within(screen.getByRole("listitem", { name: "Refactors" }));
  expect(row.getByText(/9 runs/)).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows", `/refinement/workflows/${FIRST}`]);
}, 950);

it("recovers a failed initial batch on heartbeat without reading every detail", async () => {
  folders([FIRST, SECOND]);
  const made = service({ list: { status: 503, body: {} } });
  renderSection();
  await screen.findByText("Refinement is unavailable. Try again later.");
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows"]);
  made.list = { body: [{ format: 1, workflows: [workflow({ runs: 9 })], lanes: [] }] };
  act(() => FakeSource.instances.at(-1)!.emit("heartbeat"));
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows", "/refinement/workflows"]);
}, 950);

it("refreshes a folder mounted after the first batch started", async () => {
  folders([FIRST, SECOND]);
  const all = await tracesApi.fetchTraceFolders();
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all.slice(0, 1));
  const batch = Promise.withResolvers<Answer>();
  const made = service({ list: batch.promise });
  const { Wrapper, client } = liveWrapper();
  admitStreams();
  render(<AgentTraces />, { wrapper: Wrapper });
  await waitFor(() => expect(made.calls).toHaveLength(1));
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all);
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folders(USER) }); });
  await screen.findByRole("listitem", { name: "Tests" });
  await waitFor(() => expect(tracesApi.fetchTraceFolder).toHaveBeenCalledWith(SECOND, expect.any(AbortSignal)));
  made.list = { body: [{ format: 1, workflows: [workflow(), workflow({ id: SECOND, runs: 9 })], lanes: [] }] };
  await act(async () => batch.resolve({ body: [{ format: 1, workflows: [workflow()], lanes: [] }] }));
  expect(await screen.findByText(/9 runs/, {}, { timeout: 400 })).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual(["/refinement/workflows", "/refinement/workflows"]);
}, 950);

it("does not replay a handled change when a new folder refreshes the batch", async () => {
  folders([FIRST, SECOND]);
  const all = await tracesApi.fetchTraceFolders();
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all.slice(0, 1));
  const made = answering({});
  const { Wrapper, client } = liveWrapper();
  admitStreams();
  render(<AgentTraces />, { wrapper: Wrapper });
  await screen.findByText(/12 runs/);
  made.one[FIRST] = detailCount(9);
  act(() => emitChange([`refinement:${FIRST}`]));
  await screen.findByText(/9 runs/);

  made.list = { body: [{ format: 1, workflows: [workflow({ runs: 9 }), workflow({ id: SECOND, runs: 14 })], lanes: [] }] };
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all);
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folders(USER) }); });
  await screen.findByText(/14 runs/);
  expect(screen.getByText(/9 runs/)).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual([
    "/refinement/workflows", `/refinement/workflows/${FIRST}`, "/refinement/workflows",
  ]);
  made.one[FIRST] = detailCount(11);
  act(() => emitChange([`refinement:${FIRST}`]));
  expect(await screen.findByText(/11 runs/)).toBeVisible();
}, 950);

it("does not replay a prior notice when the list remounts on a retained stream", async () => {
  folders();
  const made = answering({});
  const { Wrapper } = liveWrapper();
  admitStreams();
  const view = render(<AgentTraces key="before" />, { wrapper: Wrapper });
  await screen.findByText(/12 runs/);
  made.one[FIRST] = detailCount(9);
  act(() => emitChange([`refinement:${FIRST}`]));
  await screen.findByText(/9 runs/);
  made.list = { body: [{ format: 1, workflows: [workflow({ runs: 10 })], lanes: [] }] };
  view.rerender(<AgentTraces key="after" />);
  await screen.findByText(/10 runs/, {}, { timeout: 400 });
  expect(made.calls.map(({ path }) => path)).toEqual([
    "/refinement/workflows", `/refinement/workflows/${FIRST}`, "/refinement/workflows",
  ]);
}, 950);

it.each(["detail", "batch"])("keeps a newer batch and refreshes older records when the workflow opens (%s first)", async (first) => {
  folders([FIRST, SECOND]);
  const all = await tracesApi.fetchTraceFolders();
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all.slice(0, 1));
  const batch = Promise.withResolvers<Answer>();
  const detail = Promise.withResolvers<Answer>();
  const made = answering({}, { one: { [FIRST]: detail.promise } });
  const { Wrapper, client } = liveWrapper();
  admitStreams();
  const view = render(<AgentTraces />, { wrapper: Wrapper });
  await screen.findByText(/12 runs/);
  act(() => emitChange([`refinement:${FIRST}`]));
  await waitFor(() => expect(made.calls).toHaveLength(2));
  made.list = batch.promise;
  vi.mocked(tracesApi.fetchTraceFolders).mockResolvedValue(all);
  await act(async () => { await client.invalidateQueries({ queryKey: tracesApi.traceKeys.folders(USER) }); });
  await waitFor(() => expect(made.calls).toHaveLength(3));
  const answer = { body: [{ format: 1, workflows: [workflow({ runs: 14 }), workflow({ id: SECOND, runs: 8 })], lanes: [] }] };
  if (first === "detail") {
    await act(async () => detail.resolve(detailCount(13)));
    await screen.findByText(/13 runs/);
  }
  await act(async () => batch.resolve(answer));
  await screen.findByText(/8 runs/);
  if (first === "batch") {
    await act(async () => detail.resolve(detailCount(13)));
    await waitFor(() => expect(client.isFetching()).toBe(0));
  }
  expect(screen.getByText(/14 runs/)).toBeVisible();
  expect(made.calls.map(({ path }) => path)).toEqual([
    "/refinement/workflows", `/refinement/workflows/${FIRST}`, "/refinement/workflows",
  ]);

  made.one[FIRST] = detailCount(15);
  view.rerender(<StrictMode><WorkflowPageView workflowId={FIRST} /></StrictMode>);
  expect(await screen.findByText(/15 runs/, {}, { timeout: 400 })).toBeVisible();
  expect(made.calls.filter(({ path }) => path === `/refinement/workflows/${FIRST}`)).toHaveLength(2);
}, 950);

it("leaves out a workflow's refinement and stops hearing its changes while a delete runs, and brings both back on a refusal", async () => {
  folders();
  answering({ workflows: [workflow({ lanes_on: 1, runs: 3 })] });
  let refuse: (cause: Error) => void = () => undefined;
  vi.spyOn(tracesApi, "deleteTraceFolder").mockReturnValue(new Promise((_resolve, reject) => { refuse = reject; }));

  renderSection();
  const row = await screen.findByRole("listitem", { name: "Refactors" });
  expect(await within(row).findByText("1 lane on · 3 runs")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${FIRST}`));
  act(markReady);

  await userEvent.click(within(row).getByRole("button", { name: "Actions for Refactors" }));
  await userEvent.click(screen.getByRole("menuitem", { name: "Delete…" }));
  await userEvent.click(within(row).getByRole("button", { name: "Delete" }));

  expect(await within(row).findByText("Deleting…")).toBeInTheDocument();
  expect(within(row).queryByText("1 lane on · 3 runs")).not.toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).not.toContain(`refinement:${FIRST}`));

  await act(async () => refuse(new Error("Refused.")));

  expect(await within(row).findByText("1 lane on · 3 runs")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${FIRST}`));
});

it("gives someone the workflow is shared with the same words and no control", async () => {
  // "ios" has a run and no record: no action says who may press it, so only the folder's owner does.
  folders([FIRST], { owner: "someone-else", runs: [run("mac", "nightly"), run("ios", "first")] });
  // To someone who may not act the service answers every record without actions.
  answering({ lanes: [lane("mac", { on: true, status: "done", grouping: "review", actions: [] }), lane("web", { actions: [] })] });

  renderWorkflow();

  const mac = await laneSection("mac");
  expect(await within(mac).findByText("On")).toBeInTheDocument();
  expect(within(mac).getByText("Done")).toBeInTheDocument();
  expect(within(mac).getByText("Group after review")).toBeInTheDocument();
  expect(within(await laneSection("web")).getByText("Off")).toBeInTheDocument();
  expect(within(await laneSection("ios")).getByText("Off")).toBeInTheDocument();
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
});

it("shows a status it doesn't know as its word, and drops a field and a button it doesn't know", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  answering({
    workflows: [workflow({ status: "paused", newer_field: { any: 1 } })],
    lanes: [lane("mac", {
      on: true, status: "resting", newer_field: "x",
      actions: [{ id: "archive", label: "Archive it", enabled: true, why_not: null, input: [] }],
    })],
  });

  renderWorkflow();

  const mac = await laneSection("mac");
  expect(await within(mac).findByText("resting")).toBeInTheDocument();
  expect(screen.getByText("paused")).toBeInTheDocument();
  expect(screen.queryByText("Archive it")).not.toBeInTheDocument();
  // The service offers this lane's record no switch and no grouping, so it reads as words.
  expect(within(mac).queryByRole("checkbox")).not.toBeInTheDocument();
  expect(within(mac).getByText("Separate")).toBeInTheDocument();
});

it("re-reads only the workflow a notice names, and changes its chip", async () => {
  folders([FIRST, SECOND], { runs: [run("mac", "nightly")] });
  const made = answering({ lanes: [lane("mac", { on: true, status: "working" })] });

  renderWorkflow();
  const mac = await laneSection("mac");
  await within(mac).findByText("Working");
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${FIRST}`));
  made.calls.length = 0;
  made.one[FIRST] = { body: { format: 1, workflows: [workflow()], lanes: [lane("mac", { on: true, status: "failed" })], runs: [], rounds: [] } };

  act(() => emitChange([`refinement:${FIRST}`]));

  await within(mac).findByText("Failed");
  expect(made.calls.filter((call) => call.path === `/refinement/workflows/${FIRST}`)).toHaveLength(1);
  expect(
    made.calls.every((call) =>
      [
        `/refinement/workflows/${FIRST}`,
        `/refinement/workflows/${FIRST}/refinements`,
        `/refinement/workflows/${FIRST}/settings`,
      ].includes(call.path),
    ),
  ).toBe(true);
});

it("hides the lanes that are off, but not one with a run going or being imported, a round working or a plan to review", async () => {
  const names = ["idle", "running", "importing", "held", "building", "review", "on"];
  folders([FIRST], {
    runs: names.map((name) => run(name, `run-${name}`, name === "running" ? { ended_at: null } : {})),
  });
  answering({
    workflows: [workflow({ hide_off: true })],
    lanes: names.map((name) => lane(name, { on: name === "on", status: name === "on" ? "done" : "off" })),
    // An import runs before its round exists. A sentence on why a run waits keeps no lane that is off.
    runs: [
      record("run-importing", { lane: "importing", importing_since: "2026-12-22T00:04:00Z" }),
      record("run-held", { lane: "held", waiting: { summary: "No repository is linked." } }),
    ],
    rounds: [
      round("run-1", { lane: "building", status: "building" }),
      round("run-2", { lane: "review", status: "plan_ready" }),
      round("run-3", { lane: "idle", status: "built" }),
    ],
  });

  renderWorkflow();

  expect(await screen.findByRole("checkbox", { name: "Hide 2 inactive lanes that are off" })).toBeChecked();
  await waitFor(() => expect(screen.queryByRole("listitem", { name: "idle lane" })).not.toBeInTheDocument());
  expect(screen.queryByRole("listitem", { name: "held lane" })).not.toBeInTheDocument();
  for (const name of ["running", "importing", "building", "review", "on"]) {
    expect(screen.getByRole("listitem", { name: `${name} lane` })).toBeInTheDocument();
  }
});

it("hides nothing until the rounds are read, then keeps a lane with a plan to review", async () => {
  folders([FIRST], { runs: [run("mac", "nightly"), run("web", "drafted")] });
  const workflows = [workflow({ hide_off: true })];
  const lanes = [lane("mac"), lane("web")];
  let read!: (answer: Answer) => void;
  // The list answers no rounds; the read that has them is held back, as right after a reload.
  const held = new Promise<Answer>((resolve) => { read = resolve; });
  answering({ workflows, lanes }, { one: { [FIRST]: held } });

  renderWorkflow();
  expect(await screen.findByRole("listitem", { name: "mac lane" })).toBeInTheDocument();
  expect(screen.getByRole("listitem", { name: "web lane" })).toBeInTheDocument();
  act(() => read({
    body: { format: 1, workflows, lanes, runs: [], rounds: [round("run-2", { lane: "web", status: "plan_ready" })] },
  }));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "mac lane" })).not.toBeInTheDocument());
  expect(screen.getByRole("listitem", { name: "web lane" })).toBeInTheDocument();
});

it("offers Hide while a lane is off, one it would keep listed too, and not where every lane is on", async () => {
  folders([FIRST, SECOND], { runs: [run("mac", "nightly", { ended_at: null })] });
  answering({
    workflows: [workflow(), workflow({ id: SECOND, name: "Tests", lanes_on: 1 })],
    lanes: [lane("mac"), lane("web", { workflow: SECOND, on: true, status: "done" })],
  });

  const view = renderWorkflow(FIRST);
  expect(await screen.findByRole("checkbox", { name: "Hide the lanes that are off" })).not.toBeChecked();
  view.unmount();

  answering(
    { workflows: [workflow({ id: SECOND, name: "Tests", lanes_on: 1 })], lanes: [lane("web", { workflow: SECOND, on: true, status: "done" })] },
    {
      one: {
        [SECOND]: {
          body: {
            format: 1,
            workflows: [workflow({ id: SECOND, name: "Tests", lanes_on: 1 })],
            lanes: [lane("web", { workflow: SECOND, on: true, status: "done" })],
            runs: [],
            rounds: [],
          },
        },
      },
    },
  );
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: SECOND, owner_id: USER, name: "Tests", created_at: "2026-12-04T10:00:00Z", groups: [], refinement: { repository: null },
  });
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue([
    { name: "web", runs: 1, has_open_run: false, newest: run("web", "second", { workflow_id: SECOND }) },
  ]);
  renderWorkflow(SECOND);
  await screen.findByRole("listitem", { name: "web lane" });
  expect(screen.queryByRole("checkbox", { name: /^Hide .*off$/ })).not.toBeInTheDocument();
});

it.each(["group", "hide_off"])("limits a refused %s settings write to its viewer, workflow and lane", async (field) => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  answering({ lanes: [lane("mac")] }, { post: () => ({ status: 403, body: { detail: "Denied" } }) });
  const { client } = renderWorkflow();
  const mac = await laneSection("mac");
  const scopeLane = field === "group" ? "mac" : "";
  const key = [...refinementKeys.settings(USER, FIRST), scopeLane];
  const others = [
    [...refinementKeys.settings(USER, FIRST), scopeLane ? "" : "mac"],
    [...refinementKeys.settings(USER, SECOND), scopeLane],
    [...refinementKeys.settings("other", FIRST), scopeLane],
  ];
  const settings = { workflow: [], lane: [] };
  act(() => { for (const scope of [key, ...others]) client.setQueryData(scope, settings); });
  if (field === "group") {
    await userEvent.selectOptions(within(mac).getByRole("combobox", { name: "Grouping" }), "Group");
  } else {
    await userEvent.click(screen.getByRole("checkbox", { name: "Hide 1 inactive lane that is off" }));
  }
  await screen.findByText("Refinement is unavailable. Try again later.");
  expect(client.getQueryData(key)).toBeUndefined();
  expect(keyRefusal(client, key)).toMatchObject({ status: 403 });
  for (const other of others) {
    expect(client.getQueryData(other)).toEqual(settings);
    expect(keyRefusal(client, other)).toBeUndefined();
  }
  expect(within(mac).getByRole("checkbox", { name: "On" })).toBeEnabled();
});

it("saves the hide tick for the workflow and hides once the workflow is read again", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const made = answering({ lanes: [lane("mac")] }, {
    post: () => {
      made.one[FIRST] = { body: { format: 1, workflows: [workflow({ hide_off: true })], lanes: [lane("mac")], runs: [], rounds: [] } };
      return { body: { format: 1, settings: [] } };
    },
  });

  renderWorkflow();
  await userEvent.click(await screen.findByRole("checkbox", { name: "Hide 1 inactive lane that is off" }));

  await waitFor(() => expect(screen.queryByRole("listitem", { name: "mac lane" })).not.toBeInTheDocument());
  expect(screen.getByRole("checkbox", { name: "Hide 1 inactive lane that is off" })).toBeChecked();
  expect(made.calls.filter((call) => call.method === "POST")).toEqual([
    { method: "POST", path: `/refinement/workflows/${FIRST}/settings/hide_off`, body: { value: "on" } },
  ]);
});

it("saves a lane's grouping and shows it from the next read", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const made = answering({ lanes: [lane("mac", { grouping: "on" })] }, {
    post: () => {
      made.one[FIRST] = { body: { format: 1, workflows: [workflow()], lanes: [lane("mac", { grouping: "off" })], runs: [], rounds: [] } };
      return { body: { format: 1, settings: [] } };
    },
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  const pick = await within(mac).findByRole("combobox", { name: "Grouping" });
  expect(pick).toHaveDisplayValue("Group");
  await userEvent.selectOptions(pick, "Separate");

  await waitFor(() => expect(pick).toHaveDisplayValue("Separate"));
  expect(made.calls.filter((call) => call.method === "POST")).toEqual([
    { method: "POST", path: `/refinement/workflows/${FIRST}/settings/group`, body: { value: "off", lane: "mac" } },
  ]);
});

it.each([
  ["a refusal", { status: 409, body: { detail: "automatic refinement isn't available yet" } } as Answer, "automatic refinement isn't available yet"],
  ["an outage", { status: 503, body: { detail: "Refinement is unavailable. Try again later." } } as Answer, "Refinement is unavailable. Try again later."],
  ["a fault of the app", { status: 500, body: null } as Answer, "Refinement is unavailable. Try again later."],
  ["no answer", "no answer" as Answer, "Refinement is unavailable. Try again later."],
])("after %s the switch goes back and the lane says why", async (_case, answer, said) => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  answering({ lanes: [lane("mac")] }, { post: () => answer });

  renderWorkflow();
  const mac = await laneSection("mac");
  const on = await within(mac).findByRole("checkbox", { name: "On" });
  await userEvent.click(on);

  expect(await within(mac).findByRole("alert")).toHaveTextContent(said);
  expect(within(mac).getByRole("checkbox", { name: "On" })).not.toBeChecked();
});

it.each([
  ["a round of its run working", { runs: [record("nightly", { round: "run-1" })], rounds: [round("run-1")] }, "Working on nightly."],
  ["a run that waits", { runs: [record("nightly", { waiting: { code: "no_credit", summary: "It waits for credit." } })] }, "It waits for credit."],
  ["nothing to start", { runs: [record("nightly")] }, "Nothing starts now. The next run the workflow reports as ended will."],
  // No loaded run has this folder, so there is no name of the app's to show.
  ["a round of a run not loaded yet", { runs: [record("older", { round: "run-1" })], rounds: [round("run-1")] }, "Working on f-older."],
])("says after the press what the lane is doing, given %s", async (_case, records, line) => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  pressed({ lanes: [lane("mac")] }, {
    format: 1, workflows: [workflow()], lanes: [lane("mac", { on: true, status: "waiting", next_run: "f-nightly" })], rounds: [],
    ...records,
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));

  expect(await within(mac).findByText(line)).toBeInTheDocument();
});

it.each([
  ["none is linked", null, "No repository is linked."],
  ["one is linked", { full_name: "acme/app", folder: "", linked_at: "2026-12-04T10:00:00Z", source_id: "mac-source" }, "The linked repository can't be reached."],
])("says why a lane waits on its repository when %s", async (_case, laneRepository, line) => {
  const refinement = { repository: null, lane_repositories: new Map(laneRepository ? [["mac", laneRepository]] : []) };
  folders([FIRST], { runs: [run("mac", "nightly")], refinement });
  const waiting = { code: "repository", summary: "The linked repository can't be reached." };
  pressed({ lanes: [lane("mac")] }, {
    format: 1, workflows: [workflow()], lanes: [lane("mac", { on: true, status: "waiting", next_run: "f-nightly" })], rounds: [],
    runs: [record("nightly", { waiting })],
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));

  expect(await within(mac).findByText(line)).toBeInTheDocument();
});

it("says what an off lane was already working on before the press, not that the press started it", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const under = { runs: [record("nightly", { round: "run-1" })], rounds: [round("run-1")] };
  pressed({ lanes: [lane("mac")], ...under }, {
    format: 1, workflows: [workflow()], lanes: [lane("mac", { on: true, status: "working" })], ...under,
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));

  expect(await within(mac).findByText("Working on nightly.")).toBeInTheDocument();
});

it("keeps the line after a press only while the records still say it", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const records = {
    format: 1, workflows: [workflow()], lanes: [lane("mac", { on: true, status: "done" })], runs: [record("nightly")],
    rounds: [],
  };
  const made = pressed({ lanes: [lane("mac")] }, records);
  const line = "Nothing starts now. The next run the workflow reports as ended will.";

  renderWorkflow();
  const mac = await laneSection("mac");
  await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));
  expect(await within(mac).findByText(line)).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${FIRST}`));

  // A change that leaves it true leaves it there.
  made.one[FIRST] = { body: { ...records, lanes: [lane("mac", { on: true, status: "done", runs: 13 })] } };
  act(() => emitChange([`refinement:${FIRST}`]));
  await within(mac).findByText("13 runs · 3 not refined yet");
  expect(within(mac).getByText(line)).toBeInTheDocument();

  made.one[FIRST] = {
    body: {
      ...records, lanes: [lane("mac", { on: true, status: "working" })],
      runs: [record("nightly"), record("later", { round: "run-2" })], rounds: [round("run-2")],
    },
  };
  act(() => emitChange([`refinement:${FIRST}`]));
  await within(mac).findByText("Working");
  expect(within(mac).queryByText(line)).not.toBeInTheDocument();
  // The line answers the press: what started later is not said as if the press had started it.
  expect(within(mac).queryByText("Working on later.")).not.toBeInTheDocument();
});

it("lists a lane the service has a record of and no loaded run", async () => {
  folders([FIRST], { runs: [] });
  answering({ workflows: [workflow({ lanes_on: 1, runs: 0 })], lanes: [lane("cloud", { on: true, status: "no_runs", runs: 0, open: 0 })] });

  renderWorkflow();

  const cloud = await laneSection("cloud");
  expect(within(cloud).getByText("No runs yet")).toBeInTheDocument();
  expect(within(cloud).getByRole("checkbox", { name: "On" })).toBeChecked();
  expect(screen.getByText("1 lane on · 0 runs")).toBeInTheDocument();
});

it("counts runs not refined yet on each lane only", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  // The service's waiting count covers enabled lanes. Each lane has its own unrefined count.
  answering({ workflows: [workflow({ lanes_on: 1, runs: 12, open: 2 })], lanes: [lane("mac", { open: 3 })] });

  renderWorkflow();

  const mac = await laneSection("mac");
  expect(await within(mac).findByText("12 runs · 3 not refined yet")).toBeInTheDocument();
  expect(screen.getByText("1 lane on · 12 runs")).toBeInTheDocument();
  expect(screen.getByText("2 waiting for a round")).toBeVisible();
});

it("drops an earlier refusal when another change to the lane is pressed", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const made = answering({ lanes: [lane("mac", { grouping: "on" })] }, {
    post: (path) => {
      if (path.endsWith("/switch")) return { status: 409, body: { detail: "automatic refinement isn't available yet" } };
      made.one[FIRST] = { body: { format: 1, workflows: [workflow()], lanes: [lane("mac", { grouping: "off" })], runs: [], rounds: [] } };
      return { body: { format: 1, settings: [] } };
    },
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));
  await within(mac).findByRole("alert");
  await userEvent.selectOptions(within(mac).getByRole("combobox", { name: "Grouping" }), "Separate");

  await waitFor(() => expect(within(mac).getByRole("combobox", { name: "Grouping" })).toHaveDisplayValue("Separate"));
  expect(within(mac).queryByRole("alert")).not.toBeInTheDocument();
});

it("ends with both switches on when the answer to the first press arrives last", async () => {
  folders([FIRST], { runs: [run("mac", "nightly"), run("web", "drafted")] });
  const after = (lanes: unknown[]) => ({ format: 1, workflows: [workflow()], lanes, runs: [], rounds: [] });
  // The service takes mac's press first, so its answer knows nothing of web's.
  const older = after([lane("mac", { on: true }), lane("web")]);
  const newer = after([lane("mac", { on: true }), lane("web", { on: true })]);
  let answerMac!: (answer: Answer) => void;
  const held = new Promise<Answer>((resolve) => { answerMac = resolve; });
  const made = answering({ lanes: [lane("mac"), lane("web")] }, {
    post: (_path, body) => {
      made.one[FIRST] = { body: newer };
      return (body as { lane: string }).lane === "mac" ? held : { body: newer };
    },
  });

  renderWorkflow();
  const mac = await laneSection("mac");
  const web = await laneSection("web");
  await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));
  await userEvent.click(await within(web).findByRole("checkbox", { name: "On" }));
  await waitFor(() => expect(within(web).getByRole("checkbox", { name: "On" })).toBeChecked());
  act(() => answerMac({ body: older }));

  // "On" is the box's name again once mac's answer has been taken in.
  expect(await within(mac).findByRole("checkbox", { name: "On" })).toBeChecked();
  await waitFor(() => expect(within(web).getByRole("checkbox", { name: "On" })).toBeChecked());
});

it("keeps what it showed when a re-read fails, and reads again on Retry", async () => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  const made = answering({ lanes: [lane("mac", { on: true, status: "working" })] });

  renderWorkflow();
  const mac = await laneSection("mac");
  await within(mac).findByText("Working");
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${FIRST}`));
  made.one[FIRST] = { status: 503, body: { detail: "Refinement is unavailable. Try again later." } };
  act(() => emitChange([`refinement:${FIRST}`]));

  const alert = (await screen.findByText("Could not refresh refinement results.")).closest('[role="alert"]') as HTMLElement;
  expect(within(mac).getByText("Working")).toBeInTheDocument();
  made.one[FIRST] = { body: { format: 1, workflows: [workflow()], lanes: [lane("mac", { on: true, status: "done" })], runs: [], rounds: [] } };
  await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await within(mac).findByText("Done")).toBeInTheDocument();
  expect(screen.queryByText("Could not refresh refinement results.")).not.toBeInTheDocument();
});

// The record format's round statuses, and one it does not have yet: only a round known to be over lets its lane go.
it.each([
  ...["plan_failed", "plan_in_master", "build_failed", "pr_opened", "pr_failed", "built", "not_published"].map((status) => [status, true] as const),
  ...["starting", "plan_queued", "planning", "plan_ready", "build_queued", "building", "pr_opening", "added_later"].map(
    (status) => [status, false] as const,
  ),
])("an off lane with a round that is %s is left out by Hide: %s", (status, left) => {
  const agent = { cli: "claude", model: "made-up-model", effort: "high" };
  const lane = { kind: "lane", run: null, group: null, sources: [] };
  const rounds = [{ ...lane, id: "run-1", lane: "mac", status, createdAt: null, retryOf: null, agent, stages: [], failure: null, retryBuild: null, retryPullRequest: null }];
  expect(hideable({ name: "mac", runs: [] }, { workflow: null, lanes: [], runs: [], rounds, tracker: null })).toBe(left);
});

it("keeps an off lane listed while the group holds its plan or an unfinished master drew from it", () => {
  const agent = { cli: "claude", model: "made-up-model", effort: "high" };
  /** A master's round in *status*, drawn from the lane *from*. */
  const master = (id: string, status: string, from: string) => ({
    id, kind: "master", run: null, group: 1, lane: null, status, createdAt: null, retryOf: null, agent, stages: [],
    failure: null, retryBuild: null, retryPullRequest: null, sources: [{ lane: from, run: "f-1", round: `${from}-1` }],
  });
  const group = {
    number: 2, done: [{ lane: "billing", round: "billing-2" }], review: [], waiting: [], failed: [], missing: [],
    picked: [], asked: false, waitsForButton: true, note: null, last: null,
  };
  const records = {
    workflow: {
      status: "idle", problem: null, lanes: 3, lanesOn: 0, runs: 3, open: 0, hideOff: true, masterDue: false,
      active: null, review: null, group, masterNow: null, replan: null,
    },
    lanes: [],
    runs: [],
    // docs' master waits for review; mobile's has its pull request.
    rounds: [master("m1", "plan_ready", "docs"), master("m0", "pr_opened", "mobile")],
    tracker: null,
  };
  expect(["billing", "docs", "mobile"].map((name) => hideable({ name, runs: [] }, records))).toEqual([false, false, true]);
});

it("keeps an off lane visible when hasOpenRun is true even if its newest run ended", () => {
  const ended = [{ ended_at: "2026-12-22T01:00:00Z" }];
  const records = { workflow: null, lanes: [], runs: [], rounds: [], tracker: null };
  expect(hideable({ name: "older-open", runs: ended, hasOpenRun: true }, records)).toBe(false);
  expect(hideable({ name: "all-ended", runs: ended, hasOpenRun: false }, records)).toBe(true);
  expect(hideable({ name: "newest-open", runs: [{ ended_at: null }], hasOpenRun: true }, records)).toBe(false);
});

it("keeps stored app lane and run counts visible on level 1 alongside mismatched service counts", async () => {
  folders([FIRST], { runs: [run("mac", "a"), run("mac", "b"), run("app-only", "c")] });
  answering({
    workflows: [workflow({ lanes_on: 1, runs: 12 })],
    lanes: [lane("mac", { on: true, status: "waiting", runs: 12, open: 3 })],
  });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  expect(await within(row).findByText("1 lane on · 12 runs")).toBeInTheDocument();
  expect(await within(row).findByText("Stored: 2 lanes · 3 runs")).toBeInTheDocument();
});

it("keeps stored app lane and run counts visible on level 1 when the refinement service holds no records", async () => {
  folders([FIRST], { runs: [run("mac", "a"), run("mac", "b")] });
  answering({ workflows: [], lanes: [] });

  renderSection();

  const row = await screen.findByRole("listitem", { name: "Refactors" });
  expect(await within(row).findByText("No refinement records yet.")).toBeInTheDocument();
  expect(await within(row).findByText("Stored: 1 lane · 2 runs")).toBeInTheDocument();
});

it("says once that refinement is unavailable on level 1, keeps stored counts, and makes no per-folder request", async () => {
  folders([FIRST, SECOND], { runs: [run("mac", "nightly")] });
  const made = service({ list: { status: 503, body: { detail: "Refinement is unavailable. Try again later." } } });

  renderSection();

  await waitFor(() => expect(screen.getAllByText("Refinement is unavailable. Try again later.")).toHaveLength(1));
  expect(await within(screen.getByRole("listitem", { name: "Refactors" })).findByText("1 lane · 1 run")).toBeInTheDocument();
  expect(made.calls.filter((call) => call.path !== "/refinement/workflows")).toEqual([]);
});

it("re-reads only the workflow a notice names across two workflows on level 1", async () => {
  folders([FIRST, SECOND], { runs: [run("mac", "nightly")] });
  const made = answering({ lanes: [lane("mac", { on: true, status: "working" })] });

  renderSection();
  await within(await screen.findByRole("listitem", { name: "Refactors" })).findByText("Stored: 1 lane · 1 run");
  await within(await screen.findByRole("listitem", { name: "Tests" })).findByText("No refinement records yet.");
  await waitFor(() => expect(streamSubjects()).toEqual(expect.arrayContaining([`refinement:${FIRST}`, `refinement:${SECOND}`])));
  made.calls.length = 0;

  act(() => emitChange([`refinement:${FIRST}`]));

  await waitFor(() => expect(made.calls.map((call) => call.path)).toEqual([`/refinement/workflows/${FIRST}`]));
});

it("leaves an owner whom Settings, Plugins leaves out only the way to turn a lane off", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: "admins_only" });
  folders([FIRST], { runs: [run("mac", "nightly"), run("cloud", "weekly"), run("new", "daily")] });
  answering({ lanes: [lane("mac", { on: true, status: "waiting" }), lane("cloud")] });

  renderWorkflow();

  expect(await within(await laneSection("mac")).findByRole("checkbox", { name: "On" })).toBeChecked();
  for (const name of ["cloud", "new"]) {
    const off = within(await laneSection(name));
    expect(off.getByText("Off")).toBeVisible();
    expect(off.queryByRole("checkbox")).toBeNull();
  }
});

it.each(["On", "Grouping"])("links a lane's %s press refused for spent credit to the balance", async (control) => {
  folders([FIRST], { runs: [run("mac", "nightly")] });
  answering({ lanes: [lane("mac")] }, { post: () => ({ status: 402, body: { detail: CREDIT_REFUSAL } }) });
  renderWorkflow();
  const mac = await laneSection("mac");
  if (control === "On") await userEvent.click(await within(mac).findByRole("checkbox", { name: "On" }));
  else await userEvent.selectOptions(await within(mac).findByRole("combobox", { name: "Grouping" }), "Group");
  expectUsageLink(await within(mac).findByRole("alert"));
});

it("links a shared refinement failure and a round's stored failure to the balance", () => {
  render(<Failure text={CREDIT_REFUSAL} />);
  expectUsageLink(screen.getByRole("alert"));
  cleanup();
  const { container } = render(<ReasonLine reason={{ code: "no_credit", summary: CREDIT_REFUSAL }} owned />);
  expectUsageLink(container);
});
