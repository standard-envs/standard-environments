import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AgentTraces } from "@/components/agent-traces";
import { REFINEMENT_OFF_TITLE } from "@/components/workflow-off-state";
import { DatasetRequestError } from "@/data/dataset-client";
import * as tracesApi from "@/data/traces-client";
import type { TraceGroup } from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowLane, WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowPageView } from "./workflow-page";

/** The plugin cards the reader is shown as the app's live rows hold them. */
const live = vi.hoisted(() => ({ cards: undefined as object[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginCards: (enabled: boolean) => (enabled ? live.cards : undefined),
}));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

/** A time *minutes* before now, as the records write one. */
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

/** The workflow's record. */
function workflowRecord(over: Record<string, unknown> = {}) {
  return {
    id: WF, name: "Refactors", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 1, runs: 1, open: 1,
    master_due: false, hide_off: false, group: null, actions: [], ...over,
  };
}

/** A lane's record. */
function laneRecord(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "off", status: "waiting", runs: 12, open: 3, next_run: null, latest: null,
    actions: [], ...over,
  };
}

/** The app's run row, ended an hour or two ago unless told otherwise. */
function run(laneName: string, name: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: `r-${laneName}-${name}`, workflow_id: WF, lane: laneName, folder: `f-${name}`, name, source_url: null,
    started_at: ago(180), last_event_at: ago(120), ended_at: ago(120),
    session_count: 4, step_count: 9, total_tokens: 48210, estimated_cost_usd: null, ...over,
  };
}

/** One uploaded trace group fixture. */
function traceGroup(status: TraceGroup["status"], over: Partial<TraceGroup> = {}): TraceGroup {
  return {
    group_id: `g-${status}`, folder_id: WF, label: `${status} session`, source: "claude-code",
    status, failure: null, uploaded_at: "2026-12-04T11:00:00Z", byte_count: 2048, lane_count: 3, ...over,
  };
}

/** A button of a record, as the service offers it. */
function action(id: string, label: string, over: Record<string, unknown> = {}) {
  return { id, label, enabled: true, why_not: null, input: [], ...over };
}

type Answer = { status?: number; body: unknown };

/** A workflow document as the app's one-workflow route answers it. */
function doc(over: { workflows?: unknown[]; lanes?: unknown[]; runs?: unknown[]; rounds?: unknown[] } = {}): Answer {
  return { body: { format: 1, workflows: [workflowRecord()], lanes: [laneRecord("mac")], runs: [], rounds: [], ...over } };
}

/** Stand in for the app's /refinement routes. */
function service(answer: Answer = doc()) {
  const made = { answer, press: null as Answer | Promise<Answer> | null, calls: [] as string[], sent: [] as unknown[] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    if (init?.method === "POST") {
      made.sent.push([path, init.body ? JSON.parse(String(init.body)) : undefined]);
      const { status = 200, body } = await (made.press ?? made.answer);
      if (status === 0) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(body), { status });
    }
    if (path.endsWith("/refinements")) {
      return new Response(JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }));
    }
    made.calls.push(path);
    return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
  }));
  return made;
}

/** The app's own reads of the workflow: its folder and its lanes. */
function app({
  lanes = [{ name: "mac", runs: 1, newest: run("mac", "nightly") }] as WorkflowLane[],
  groups = [] as TraceGroup[],
  owner = USER,
  setUp = true,
  linked = false,
} = {}) {
  const folder = { folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
  const repository = linked ? ({} as never) : null;
  return {
    folder: vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
      ...folder, groups, refinement: setUp ? { repository } : null,
    }),
    lanes: vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue(lanes),
    runs: vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]),
  };
}

/** Mount level 2 inside the tab's live stream. */
function renderPage(log = false) {
  const { Wrapper } = liveWrapper();
  return render(<WorkflowPageView workflowId={WF} log={log} />, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  live.cards = undefined;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens level 2 with the workflow's lanes, and asks the service nothing, where refinement is not set up", async () => {
  const nightly = run("control-plane", "nightly", { ended_at: null, session_count: 19 });
  const ended = run("evals-prod", "older", { ended_at: "2026-12-25T18:10:00Z", session_count: 5 });
  const { runs } = app({
    setUp: false,
    lanes: [
      { name: "control-plane", runs: 2, newest: nightly },
      { name: "evals-prod", runs: 1, newest: ended },
    ],
  });
  const made = service();
  renderPage();

  const trail = await screen.findByRole("navigation", { name: "Where you are" });
  expect(within(trail).getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  const cp = await screen.findByRole("listitem", { name: "control-plane lane" });
  expect(cp).toHaveClass("opacity-60");
  expect(within(cp).getByRole("link", { name: "control-plane" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/lanes/control-plane`,
  );
  expect(within(cp).getByText("running")).toBeInTheDocument();
  expect(within(cp).getByText(/^2 runs · /)).toBeInTheDocument();
  expect(within(cp).getByRole("link", { name: "Settings for control-plane" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/lanes/control-plane`,
  );
  expect(within(cp).getByRole("combobox", { name: "Grouping" })).toBeDisabled();
  expect(within(cp).getByRole("combobox", { name: "Grouping" })).toHaveAttribute("title", REFINEMENT_OFF_TITLE);
  expect(within(cp).getByRole("checkbox", { name: "On" })).toBeDisabled();
  expect(screen.queryByText("This page was not found.")).not.toBeInTheDocument();
  expect(made.calls).toEqual([]);
  expect(runs).not.toHaveBeenCalled();
  // Level 2 listens only to trace_folder, never trace_run or gateway_calls.
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects().some((s) => s.startsWith("trace_run:") || s.startsWith("gateway_calls:"))).toBe(false);
});

it("still returns not found for ?view=log when refinement is not set up", async () => {
  app({ setUp: false });
  const made = service();
  renderPage(true);
  expect(await screen.findByText("This page was not found.")).toBeInTheDocument();
  expect(made.calls).toEqual([]);
});

it("renders uploaded trace groups at the foot of level 2 with colored statuses and Open links", async () => {
  app({
    setUp: false,
    lanes: [],
    groups: [
      traceGroup("uploaded"),
      traceGroup("converting"),
      traceGroup("ready", { lane_count: 1 }),
      traceGroup("failed", { failure: "no lead lane in the upload" }),
    ],
  });
  renderPage();
  const uploaded = await screen.findByRole("region", { name: "Uploaded traces" });
  const tones = { uploaded: "text-muted", converting: "text-accent", ready: "text-ok", failed: "text-err" } as const;
  for (const [status, tone] of Object.entries(tones)) {
    const item = within(uploaded).getByRole("listitem", { name: `${status} session` });
    expect(within(item).getByText(status)).toHaveClass(tone);
    expect(within(item).getByRole("link", { name: `Open ${status} session` })).toHaveAttribute("href", `/tasks/traces/g-${status}`);
  }
  expect(within(uploaded).getByText("no lead lane in the upload")).toHaveClass("text-err");
});

it("offers its owner the download, and shows why none started", async () => {
  app();
  service();
  renderPage();
  const button = await screen.findByRole("button", { name: "Download" });
  const others = globalThis.fetch;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) =>
    url.endsWith("/archive")
      ? Response.json({ detail: "Refinement is unavailable. Try again later." }, { status: 503 })
      : others(url, init)));
  await userEvent.click(button);
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toHaveAttribute("role", "alert");
  expect(screen.getByRole("button", { name: "Download" })).toBeEnabled();
});

it("offers no download or settings to someone the workflow is shared with, and keeps Event log on level 2", async () => {
  app({ owner: "someone-else" });
  service();
  renderPage();
  await screen.findByRole("listitem", { name: "mac lane" });
  expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
  expect(screen.queryByRole("link", { name: /settings/i })).toBeNull();
  expect(screen.getByRole("link", { name: "Event log" })).toHaveAttribute("href", `/tasks/workflows/${WF}?view=log`);
});

it("says it is loading until the folder answers", () => {
  app().folder.mockReturnValue(new Promise(() => {}));
  service();
  renderPage();
  expect(screen.getByText("Loading workflow…")).toBeInTheDocument();
});

it("says a workflow that is gone or not the reader's was not found, with no Retry", async () => {
  app().folder.mockRejectedValue(new DatasetRequestError("Trace not found", 404));
  service();
  renderPage();
  expect(await screen.findByText("This workflow was not found.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
});

it.each([
  ["loading", () => app().folder.mockReturnValue(new Promise(() => undefined)), "Loading workflow…"],
  ["gone", () => app().folder.mockRejectedValue(new DatasetRequestError("Trace not found", 404)), "This workflow was not found."],
  ["unreadable", () => app().folder.mockRejectedValue(new DatasetRequestError("broke", 500)), "Could not load this workflow."],
  ["shown", () => app({ setUp: false }), "Workflows"],
])("scrolls in itself when %s, as the app shell clips what overflows", async (_state, arrange, words) => {
  arrange();
  service();
  const { container } = renderPage();
  await screen.findByText(words);
  expect(container.firstElementChild).toHaveClass("h-full", "overflow-y-auto");
});

it("offers Retry when the app's read fails, and shows the workflow once it answers", async () => {
  const { folder } = app();
  folder.mockRejectedValueOnce(new DatasetRequestError("broke", 500));
  service();
  renderPage();
  expect(await screen.findByText("Could not load this workflow.")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { level: 1, name: "Refactors" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
});

it("keeps the lanes, without disabled off-state controls, while the service does not answer, and reads again on Retry", async () => {
  app();
  const made = service({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  renderPage();
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  const mac = await screen.findByRole("listitem", { name: "mac lane" });
  expect(within(mac).getByRole("link", { name: "mac" })).toHaveAttribute("href", `/tasks/workflows/${WF}/lanes/mac`);
  expect(within(mac).queryByRole("checkbox")).not.toBeInTheDocument();

  made.answer = doc();
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await within(mac).findByText("Waiting")).toBeInTheDocument();
  expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
});

it("lists a lane the service knows that has no app run yet, with its counts", async () => {
  app();
  service(doc({ lanes: [laneRecord("mac"), laneRecord("web", { runs: 30, open: 0 })] }));
  renderPage();
  const web = await screen.findByRole("listitem", { name: "web lane" });
  expect(within(web).getByText("30 runs · 0 not refined yet")).toBeInTheDocument();
});

it("always links the workflow's name on level 1 to level 2 whether refinement is set up or not", async () => {
  for (const setUp of [true, false]) {
    app({ setUp });
    service({ body: [{ format: 1, workflows: [], lanes: [] }] });
    const { Wrapper } = liveWrapper();
    const view = render(<AgentTraces />, { wrapper: Wrapper });
    const card = await screen.findByRole("listitem", { name: "Refactors" });
    expect(within(card).getByRole("link", { name: "Refactors" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
    view.unmount();
  }
});

it("offers the owner the workflow's settings and each lane's when service is on, and someone it is shared with none", async () => {
  app({ lanes: [{ name: "a&b", runs: 1, newest: run("a&b", "nightly") }] });
  service(doc({ lanes: [laneRecord("a&b")] }));
  const view = renderPage();
  const settings = `/tasks/workflows/${WF}/settings`;
  expect(await screen.findByRole("link", { name: "a&b settings" })).toHaveAttribute("href", `${settings}?lane=a%26b`);
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute("href", settings);
  view.unmount();

  app({ lanes: [{ name: "a&b", runs: 1, newest: run("a&b", "nightly") }], owner: "someone-else" });
  renderPage();
  await screen.findByRole("listitem", { name: "a&b lane" });
  expect(screen.queryByRole("link", { name: /settings/i })).toBeNull();
});

it("turns a lane on and groups it from level 2", async () => {
  const takes = (name: string, type: string, choices: string[] | null) => [{ name, type, choices, required: true }];
  const off = laneRecord("mac", {
    on: false,
    status: "off",
    actions: [
      action("switch", "On", { input: takes("on", "boolean", null) }),
      action("group", "Grouping", { input: takes("group", "choice", ["on", "review", "off"]) }),
    ],
  });
  app();
  const made = service(doc({ lanes: [off] }));
  renderPage();

  const mac = within(await screen.findByRole("listitem", { name: "mac lane" }));
  await userEvent.click(await mac.findByRole("checkbox", { name: "On" }));
  await userEvent.selectOptions(mac.getByRole("combobox", { name: "Grouping" }), "review");

  await waitFor(() => expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/switch`, { lane: "mac", on: true }],
    [`/refinement/workflows/${WF}/settings/group`, { value: "review", lane: "mac" }],
  ]));
});

it("hides the lanes that are off on level 2, but not one with a run still going", async () => {
  app({
    lanes: [
      { name: "mac", runs: 1, newest: run("mac", "nightly") },
      { name: "linux", runs: 2, newest: run("linux", "going", { ended_at: null }) },
    ],
  });
  service(doc({
    workflows: [workflowRecord({ hide_off: true })],
    lanes: [laneRecord("mac", { on: false, status: "off" }), laneRecord("linux", { on: false, status: "off" })],
  }));
  renderPage();

  expect(await screen.findByRole("checkbox", { name: "Hide the lanes that are off" })).toBeChecked();
  expect(screen.getByRole("listitem", { name: "linux lane" })).toBeInTheDocument();
  expect(screen.queryByRole("listitem", { name: "mac lane" })).not.toBeInTheDocument();
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(screen.getByRole("listitem", { name: "linux lane" })).toBeInTheDocument();
});
