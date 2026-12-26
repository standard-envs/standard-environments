import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { formatDayTime } from "@/components/workflow-crumbs";
import { REFINEMENT_OFF_TITLE } from "@/components/workflow-off-state";
import * as analysesApi from "@/data/analyses-client";
import { recordsOf, refinementKeys } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowLaneView } from "./lane-page";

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

/** A run's record: finished, not refined, no round. */
function record(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, lane: "mac", name: `f-${name}`, started_at: ago(200), saved_at: ago(190), finished: true, trace_files: 0,
    refined: false, refined_by: null, refined_at: null, importing_since: null, waiting: null, outcomes: null,
    board: null, rounds: [], round: null, actions: [], ...over,
  };
}

/** One of a round's three steps. */
function stage(label: string, position: number, status: string, started?: string, ended?: string) {
  return { label, position, status, started_at: started ?? null, ended_at: ended ?? null };
}

/** A lane's round. */
function round(id: string, over: Record<string, unknown> = {}) {
  return {
    id, kind: "lane", workflow: WF, lane: "mac", run: "f-nightly", created_at: ago(40), status: "planning",
    grouped: false, retry_of: null, group: null, sources: [],
    agent: { cli: "claude", model: "made-up-model", effort: "high", own_login: false },
    stages: [stage("plan", 1, "running", ago(40)), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")],
    failure: null, actions: [], ...over,
  };
}

/** Grade counts with *over* and nothing else. */
function tally(over: Record<string, number> = {}) {
  return { outcome: 0, round: 0, finding: 0, reopen: 0, regression: 0, mistake: 0, wrong: 0, ...over };
}

/** A run with its one round in *status*. */
function refinedBy(status: string, over: Record<string, unknown> = {}) {
  return {
    runs: [record("nightly", { refined: true, refined_by: "loop", refined_at: ago(40), rounds: ["r1"], round: "r1" })],
    rounds: [round("r1", { status, ...over })],
  };
}

/** The app's run list row. */
function run(laneName: string, name: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: `r-${laneName}-${name}`, workflow_id: WF, lane: laneName, folder: `f-${name}`, name, source_url: null,
    started_at: ago(180), last_event_at: ago(120), ended_at: ago(120),
    session_count: 4, step_count: 9, total_tokens: 48210, estimated_cost_usd: null, ...over,
  };
}

/** A button of a record, as the service offers it. */
function action(id: string, label: string, over: Record<string, unknown> = {}) {
  return { id, label, enabled: true, why_not: null, input: [], ...over };
}

/** A finished run's two buttons. */
function buttons(label = "Refine this run") {
  return [action("refine", label), action("mark_refined", "Refined")];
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
    made.calls.push(path);
    return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
  }));
  return made;
}

/** The app's own reads for level 3: folder + lane-filtered runs. */
function app({ runs = [run("mac", "nightly")], owner = USER, setUp = true, linked = false } = {}) {
  const folder = { folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
  const repository = linked ? ({} as never) : null;
  return {
    folder: vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
      ...folder, groups: [], refinement: setUp ? { repository } : null,
    }),
    runs: vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs),
  };
}

/** Mount level 3 inside the tab's live stream. */
function renderLane(laneName = "mac", client?: QueryClient) {
  const { Wrapper } = liveWrapper(client);
  return render(<WorkflowLaneView workflowId={WF} lane={laneName} />, { wrapper: Wrapper });
}

/** One run's row on level 3. */
async function row(name: string) {
  return screen.findByRole("listitem", { name });
}

/** The words of each step of the row's newest round. */
function steps(within_: HTMLElement) {
  const [newest] = within(within_).getAllByRole("list", { name: "Steps" });
  return within(newest).getAllByRole("listitem").map((item) => item.textContent);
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

it("formats timestamps as Mon DD at HH:MM deterministically", () => {
  expect(formatDayTime("2026-12-25T18:10:00Z", "UTC")).toBe("Dec 25 at 18:10");
});

it("opens level 3 with real runs when refinement is off, shows End run and trace files, and subscribes only to trace_folder", async () => {
  const liveRun = run("control-plane", "run-live", {
    ended_at: null,
    started_at: "2026-12-25T18:10:00Z",
    session_count: 19,
  });
  const endedRun = run("control-plane", "run-done", {
    ended_at: "2026-12-24T09:05:00Z",
    session_count: 1,
  });
  const { runs } = app({ setUp: false, runs: [liveRun, endedRun] });
  const made = service();

  renderLane("control-plane");

  const trail = await screen.findByRole("navigation", { name: "Where you are" });
  expect(within(trail).getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(within(trail).getByRole("link", { name: "Refactors" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(screen.getByRole("heading", { level: 1, name: "control-plane" })).toBeInTheDocument();
  expect(runs).toHaveBeenCalledWith(WF, undefined, expect.anything(), "control-plane");
  expect(made.calls).toEqual([]);

  const liveRow = await row("run-live");
  expect(within(liveRow).getByText("running")).toBeInTheDocument();
  expect(within(liveRow).getByRole("link", { name: "run-live" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/runs/${liveRun.run_id}`,
  );
  expect(within(liveRow).getByText(/19 trace files/)).toBeInTheDocument();
  expect(within(liveRow).getByRole("button", { name: "End run" })).toBeEnabled();
  expect(within(liveRow).getByRole("combobox", { name: "Run CLI" })).toBeDisabled();
  expect(within(liveRow).getByRole("combobox", { name: "Run CLI" })).toHaveAttribute("title", REFINEMENT_OFF_TITLE);
  expect(within(liveRow).getByRole("button", { name: "Refine this run" })).toBeDisabled();
  expect(within(liveRow).getByRole("checkbox", { name: "Refined" })).toBeDisabled();

  const doneRow = await row("run-done");
  expect(within(doneRow).queryByText("running")).not.toBeInTheDocument();
  expect(within(doneRow).queryByRole("button", { name: "End run" })).not.toBeInTheDocument();
  expect(within(doneRow).getByText(/1 trace file$/)).toBeInTheDocument();

  // STA-1610 live rule: no per-row trace_run and no gateway_calls on level 3.
  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects().some((s) => s.startsWith("trace_run:") || s.startsWith("gateway_calls:"))).toBe(false);
});

it("pages runs with Show more passing both before and lane", async () => {
  const first = Array.from({ length: 50 }, (_, index) => run("mac", `run-${index}`));
  const older = run("mac", "old");
  const { runs } = app({ setUp: false });
  runs.mockImplementation(async (_id, before) => (before ? [older] : first));

  renderLane("mac");
  await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
  expect(await row("old")).toBeInTheDocument();
  expect(runs).toHaveBeenLastCalledWith(WF, "r-mac-run-49", expect.anything(), "mac");
});

it("shows existing lane Settings link on level 3 for owner when service is on", async () => {
  app({ runs: [run("a&b", "nightly")] });
  service(doc({ lanes: [laneRecord("a&b")] }));
  renderLane("a&b");
  expect(await screen.findByRole("link", { name: "Settings" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WF}/settings?lane=a%26b`,
  );
});

it("shows a building round's three steps, and the opened PR after a notice, without a remount", async () => {
  app();
  const made = service(doc(refinedBy("building", {
    stages: [
      stage("plan", 1, "done", ago(60), ago(30)), stage("build", 2, "running", ago(12)), stage("pull_request", 3, "waiting"),
    ],
  })));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText("Building")).toBeInTheDocument();
  expect(within(nightly).getByText(/claude · made-up-model · high · 40m ago/)).toBeInTheDocument();
  expect(steps(nightly)).toEqual(["Plan done 30m ago", "Build running, started 12m ago", "Pull request waiting"]);

  made.answer = doc(refinedBy("pr_opened", {
    stages: [
      stage("plan", 1, "done", ago(60), ago(30)), stage("build", 2, "done", ago(12), ago(2)),
      stage("pull_request", 3, "done", undefined, ago(1)),
    ],
  }));
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));

  expect(await within(nightly).findByText("PR opened")).toBeInTheDocument();
  expect(steps(nightly)).toEqual(["Plan done 30m ago", "Build done 2m ago", "Pull request done 1m ago"]);
  expect(nightly).toBeInTheDocument();
});

it("shows what changed while the reader was away, with no notice, on coming back", async () => {
  app();
  const made = service(doc(refinedBy("building")));
  const { Wrapper } = liveWrapper();
  const view = render(<WorkflowLaneView workflowId={WF} lane="mac" />, { wrapper: Wrapper });
  expect(await within(await row("nightly")).findByText("Building")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());

  view.rerender(<></>);
  await waitFor(() => expect(streamSubjects()).not.toContain(`refinement:${WF}`));
  made.answer = doc(refinedBy("pr_opened"));
  view.rerender(<WorkflowLaneView workflowId={WF} lane="mac" />);

  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());
  expect(await within(await row("nightly")).findByText("PR opened")).toBeInTheDocument();
});

it("keeps the runs, with no status, while the service does not answer, and reads again on Retry", async () => {
  app();
  const made = service({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  renderLane();
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  const nightly = await row("nightly");
  expect(within(nightly).getByRole("link", { name: "nightly" })).toHaveAttribute(
    "href", `/tasks/workflows/${WF}/runs/r-mac-nightly`,
  );
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
  expect(within(nightly).queryByText(/no report from the workflow/)).not.toBeInTheDocument();
  expect(within(nightly).queryByRole("button")).not.toBeInTheDocument();

  made.answer = doc({ runs: [record("nightly")] });
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await within(nightly).findByText("Waiting")).toBeInTheDocument();
  expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
});

it("says there is no report of the end of a run the service has no record of, with no status", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "unsent")] });
  service(doc({ runs: [record("nightly")] }));
  renderLane();
  const unsent = await row("unsent");
  expect(await within(unsent).findByText("Trace to Skill has no report from the workflow that this run ended.")).toBeInTheDocument();
  expect(within(unsent).queryByText("Waiting")).not.toBeInTheDocument();
  expect(within(await row("nightly")).queryByText(/no report from the workflow/)).not.toBeInTheDocument();
});

it("shows a waiting run's reason, and which run is next", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "earlier")] });
  service(doc({
    lanes: [laneRecord("mac", { next_run: "f-nightly" })],
    runs: [
      record("nightly", { waiting: { code: "no_target", summary: "No target is set in Loop settings." } }),
      record("earlier"),
    ],
  }));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText("Waiting")).toBeInTheDocument();
  expect(within(nightly).getByText("Next to refine")).toBeInTheDocument();
  expect(within(nightly).getByText("No target is set in Loop settings.")).toBeInTheDocument();
  expect(within(await row("earlier")).queryByText("Next to refine")).not.toBeInTheDocument();
});

it.each([
  ["Lane off", { on: false }, {}],
  ["Being saved", {}, { finished: false }],
  ["Skipped: from before the lane was set up", {}, { refined: true, refined_by: "start" }],
  ["Importing the run's traces", {}, { importing_since: ago(3), finished: true }],
])("shows %s for a run without a round that says so", async (words, laneOver, runOver) => {
  app();
  service(doc({ lanes: [laneRecord("mac", laneOver)], runs: [record("nightly", runOver)] }));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText(words)).toBeInTheDocument();
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
  expect(within(nightly).queryByRole("button")).not.toBeInTheDocument();
});

it("says since when a run has been importing, and when one was marked done", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "hand")] });
  service(doc({
    runs: [
      record("nightly", { importing_since: ago(3) }),
      record("hand", { refined: true, refined_by: "user", refined_at: ago(300) }),
    ],
  }));
  renderLane();
  expect(await within(await row("nightly")).findByText("since 3m ago")).toBeInTheDocument();
  const hand = await row("hand");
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
  ["pr_opening", "Opening the PR", "text-accent"],
  ["pr_opened", "PR opened", "text-ok"],
  ["built", "Built", "text-ok"],
  ["plan_failed", "Plan failed", "text-err"],
  ["build_failed", "Build failed", "text-err"],
  ["pr_failed", "PR failed", "text-err"],
  ["a_new_status", "a_new_status", "text-muted"],
])("words a %s round as %s", async (status, words, tone) => {
  app();
  service(doc(refinedBy(status, { stages: [] })));
  renderLane();
  const chip = await within(await row("nightly")).findByText(words);
  expect(chip).toHaveClass(tone);
});

it("shows why a round failed, and folds the earlier rounds under their count", async () => {
  app();
  service(doc({
    runs: [record("nightly", { refined: true, refined_by: "loop", rounds: ["r1", "r2"], round: "r2" })],
    rounds: [
      round("r1", { status: "plan_failed", created_at: ago(90), failure: { code: "plan_failed", summary: "Planning failed." } }),
      round("r2", {
        status: "build_failed", retry_of: "r1", failure: { code: "build_failed", summary: "The build failed." },
      }),
    ],
  }));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText("The build failed.")).toBeInTheDocument();
  expect(within(nightly).getByText("tried again after a failed round")).toBeInTheDocument();
  const earlier = within(nightly).getByText("1 earlier round").closest("details") as HTMLElement;
  expect(earlier).not.toHaveAttribute("open");
  expect(within(earlier).getByText("Plan failed")).toBeInTheDocument();
  expect(within(earlier).getByText("Planning failed.")).toBeInTheDocument();
  expect(within(earlier).queryByText("The build failed.")).not.toBeInTheDocument();
});

it("shows grade counts and prefers record trace_files over session_count", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "quiet", { session_count: 3 })] });
  service(doc({
    runs: [
      record("nightly", {
        trace_files: 192,
        outcomes: {
          counts: tally({ outcome: 2, finding: 5 }),
          seats: [{ seat: "builder", models: ["made-up-model"], pr_rounds: 1, ...tally({ outcome: 2, finding: 5 }) }],
        },
      }),
      record("quiet", { outcomes: { counts: tally(), seats: [] } }),
    ],
  }));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText("2 PRs merged · 5 findings")).toBeInTheDocument();
  expect(within(nightly).getByText(/192 trace files/)).toBeInTheDocument();
  const seat = within(nightly).getByRole("row", { name: /builder/ });
  expect(within(seat).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(
    ["builder", "made-up-model", "2", "1", "0", "5", "0", "0", "0", "0"],
  );
  const quiet = await row("quiet");
  expect(within(quiet).queryByRole("table")).not.toBeInTheDocument();
  expect(within(quiet).getByText(/3 trace files/)).toBeInTheDocument();
});

it("reads the rounds when the list had cached the workflow without them", async () => {
  app();
  const made = service(doc(refinedBy("building")));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const listed = { format: 1, workflows: [workflowRecord()], lanes: [{ ...laneRecord("mac"), actions: [] }] };
  client.setQueryData(refinementKeys.workflow(USER, WF), recordsOf([listed as never], WF));
  renderLane("mac", client);
  expect(await within(await row("nightly")).findByText("Building")).toBeInTheDocument();
  expect(made.calls).toEqual([`/refinement/workflows/${WF}`]);
});

it("sends a run's folder and the newest round it shows, and nothing twice while it waits", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "unsent")] });
  const made = service(doc({
    runs: [record("nightly", { refined: true, refined_by: "loop", rounds: ["r1"], round: "r1", actions: buttons("Refine again") })],
    rounds: [round("r1", { status: "pr_opened", stages: [] })],
  }));
  let answer: (held: Answer) => void = () => {};
  made.press = new Promise<Answer>((done) => { answer = done; });
  renderLane();
  const unsent = await row("unsent");
  await userEvent.click(await within(unsent).findByRole("button", { name: "Refine this run" }));
  const sending = within(unsent).getByRole("button", { name: "Sending…" });
  expect(sending).toBeDisabled();
  await userEvent.click(sending);
  await userEvent.click(within(await row("nightly")).getByRole("button", { name: "Refine again" }));
  expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/refine`, { lane: "mac", run: "f-unsent", seen: null }],
    [`/refinement/workflows/${WF}/refine`, { lane: "mac", run: "f-nightly", seen: "r1" }],
  ]);

  made.answer = doc({
    runs: [record("unsent", { waiting: { code: "not_started_yet", summary: "The round has not started yet." }, actions: buttons() })],
  });
  act(() => answer(made.answer));
  expect(await within(unsent).findByText("The round has not started yet.")).toBeInTheDocument();
  expect(within(unsent).getByRole("button", { name: "Refine this run" })).toBeEnabled();
});

it.each([
  ["someone the workflow is shared with", "someone-else", buttons()],
  ["an owner whose records offer none", USER, []],
])("draws no button on a run for %s", async (_who, owner, actions) => {
  app({ owner });
  service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1", actions })],
    rounds: [round("r1", { status: "build_failed", actions: owner === USER ? [] : [action("retry_build", "Retry the build")] })],
  }));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText("Build failed")).toBeInTheDocument();
  expect(within(nightly).queryByRole("button")).not.toBeInTheDocument();
});

it("switches a button off with why where the record says no, and says one reason once", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "saving")] });
  const taken = "A round is already starting from this run";
  service(doc({
    runs: [
      record("nightly", {
        actions: [
          action("refine", "Refine again", { enabled: false, why_not: taken }),
          action("mark_refined", "Refined", { enabled: false, why_not: taken }),
        ],
      }),
      record("saving", {
        finished: false,
        actions: [action("refine", "Refine this run", { enabled: false, why_not: "This run is still being saved" }), action("mark_refined", "Refined")],
      }),
    ],
  }));
  renderLane();
  const nightly = await row("nightly");
  expect(await within(nightly).findByRole("button", { name: "Refine again" })).toBeDisabled();
  expect(within(nightly).getByRole("button", { name: "Mark as refined" })).toBeDisabled();
  expect(within(nightly).getAllByText(taken)).toHaveLength(1);
  const saving = await row("saving");
  expect(within(saving).getByRole("button", { name: "Refine this run" })).toBeDisabled();
  expect(within(saving).getByRole("button", { name: "Mark as refined" })).toBeEnabled();
  expect(within(saving).getByText("This run is still being saved")).toBeInTheDocument();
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
])("after a %s to a press says so, reads once more and presses nothing again", async (status, detail, said) => {
  app();
  const made = service(doc({ runs: [record("nightly", { actions: buttons() })] }));
  made.press = { status, body: { detail } };
  renderLane();
  const nightly = await row("nightly");
  const refineBtn = await within(nightly).findByRole("button", { name: "Refine this run" });
  const reads = made.calls.length;
  await userEvent.click(refineBtn);
  expect((await within(nightly).findByRole("alert")).textContent).toBe(said);
  await waitFor(() => expect(made.calls).toHaveLength(reads + 1));
  expect(made.sent).toHaveLength(1);
  expect(within(nightly).getByRole("button", { name: "Refine this run" })).toBeEnabled();
});

it.each([
  [false, "Mark as refined", true],
  [true, "Mark as not refined", false],
])("marks a run whose refined is %s with the other value", async (refined, name, sent) => {
  app({ runs: [run("mac", "nightly"), run("mac", "unsent")] });
  const made = service(doc({ runs: [record("nightly", { refined, actions: buttons() })] }));
  renderLane();
  const nightly = await row("nightly");
  const btn = await within(nightly).findByRole("button", { name });
  expect(within(await row("unsent")).queryByRole("button", { name: /^Mark/ })).not.toBeInTheDocument();
  await userEvent.click(btn);
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/mark`, { lane: "mac", run: "f-nightly", refined: sent }]]);
});

it("offers failed build and pull request retry buttons and links started plans", async () => {
  app({ runs: [run("mac", "failed"), run("mac", "prfail")] });
  const at = (plan: string) => [stage("plan", 1, plan), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")];
  const made = service(doc({
    runs: [
      record("failed", { rounds: ["r1"], round: "r1" }),
      record("prfail", { rounds: ["r2"], round: "r2" }),
    ],
    rounds: [
      round("r1", { status: "build_failed", stages: at("done"), actions: [action("retry_build", "Retry the build")] }),
      round("r2", { status: "pr_failed", stages: at("done"), actions: [action("retry_pull_request", "Retry the pull request")] }),
    ],
  }));
  renderLane();
  const failed = await row("failed");
  expect(await within(failed).findByRole("link", { name: "Open the plan" })).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/r1`);
  await userEvent.click(within(failed).getByRole("button", { name: "Retry the build" }));
  await userEvent.click(within(await row("prfail")).getByRole("button", { name: "Retry the pull request" }));
  expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/rounds/r1/build/retry`, undefined],
    [`/refinement/workflows/${WF}/rounds/r2/pull-request/retry`, undefined],
  ]);
});

it("draws nothing that starts a job for an owner whom Settings, Plugins leaves out, and keeps the rest", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: "admins_only" });
  app();
  const failed = refinedBy("build_failed", {
    stages: [stage("plan", 1, "done"), stage("build", 2, "failed"), stage("pull_request", 3, "waiting")],
    actions: [action("retry_build", "Retry the build")],
  });
  service(doc({
    rounds: failed.rounds,
    runs: [{ ...failed.runs[0], actions: buttons("Refine again") }],
  }));
  renderLane();
  const nightly = within(await row("nightly"));
  expect(await nightly.findByRole("link", { name: "Open the plan" })).toBeVisible();
  expect(nightly.getByRole("button", { name: "Mark as not refined" })).toBeEnabled();
  expect(screen.queryAllByRole("button", { name: /Refine|Retry/ })).toEqual([]);
});
