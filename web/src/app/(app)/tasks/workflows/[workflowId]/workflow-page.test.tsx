import { QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { AgentTraces } from "@/components/agent-traces";
import * as analysesApi from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import { recordsOf, refinementKeys } from "@/data/refinement-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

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

// The service's records, with every field its record format requires.
/** The workflow's record. */
function workflowRecord(over: Record<string, unknown> = {}) {
  return {
    id: WF, name: "Refactors", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 1, runs: 1, open: 1,
    master_due: false, hide_off: false, group: null, actions: [], ...over,
  };
}

/** A lane's record. */
function lane(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "off", status: "waiting", runs: 12, open: 3, next_run: null, latest: null,
    actions: [], ...over,
  };
}

/** A run's record: finished, not refined, no round. The service names it by the run's folder, not the run's name. */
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

/** The app's run list row, ended an hour or two ago unless told otherwise. */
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
  return { body: { format: 1, workflows: [workflowRecord()], lanes: [lane("mac")], runs: [], rounds: [], ...over } };
}

/**
 * Stand in for the app's /refinement routes; `answer` is what the next read gets and
 * `press` what a button's POST gets, with status 0 for a connection that drops.
 */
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
    // The custom refinements card reads its own list; these tests ask nothing of it.
    if (path.endsWith("/refinements")) {
      return new Response(JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }));
    }
    made.calls.push(path);
    return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
  }));
  return made;
}

/** The app's own reads of the workflow: its folder and its runs. */
function app({ runs = [run("mac", "nightly")], owner = USER, setUp = true, linked = false } = {}) {
  const folder = {
    folder_id: WF, owner_id: owner, name: "Refactors", created_at: "2026-12-04T10:00:00Z",
  };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
  // The page asks only whether a repository is linked, not which.
  const repository = linked ? ({} as never) : null;
  return {
    folder: vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
      ...folder, groups: [], refinement: setUp ? { repository } : null,
    }),
    runs: vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs),
  };
}

/** Mount the page inside the tab's live stream. */
function renderPage(client?: QueryClient) {
  const { Wrapper } = liveWrapper(client);
  return render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
}

/** One run's row, once its lane is shown. */
async function row(name: string, laneName = "mac") {
  return within(await screen.findByRole("region", { name: `${laneName} lane` })).findByRole("listitem", { name });
}

/** A row once the service's records are on screen, read off the line under the heading. */
async function refinedRow(name: string, laneName = "mac") {
  await screen.findByText("1 lane on · 1 run");
  return row(name, laneName);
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

it("offers no download to someone the workflow is shared with", async () => {
  app({ owner: "someone-else" });
  service();
  renderPage();
  await row("nightly");
  expect(screen.queryByRole("button", { name: "Download" })).toBeNull();
});

it("shows a building round's three steps, and the opened PR after a notice, without a remount", async () => {
  app();
  const made = service(doc(refinedBy("building", {
    stages: [
      stage("plan", 1, "done", ago(60), ago(30)), stage("build", 2, "running", ago(12)), stage("pull_request", 3, "waiting"),
    ],
  })));
  renderPage();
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
  const view = render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  expect(await within(await row("nightly")).findByText("Building")).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());

  view.rerender(<></>);
  await waitFor(() => expect(streamSubjects()).not.toContain(`refinement:${WF}`));
  made.answer = doc(refinedBy("pr_opened"));
  view.rerender(<WorkflowPageView workflowId={WF} />);

  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => markReady());
  expect(await within(await row("nightly")).findByText("PR opened")).toBeInTheDocument();
});

it("says the page was not found, and asks the service nothing, where refinement is not set up", async () => {
  const { runs } = app({ setUp: false });
  const made = service();
  renderPage();
  expect(await screen.findByText("This page was not found.")).toBeInTheDocument();
  expect(made.calls).toEqual([]);
  expect(runs).not.toHaveBeenCalled();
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
  ["not set up", () => app({ setUp: false }), "This page was not found."],
  ["shown", () => app(), "Workflows"],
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

it("keeps the runs, with no status, while the service does not answer, and reads again on Retry", async () => {
  app();
  const made = service({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  renderPage();
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  const nightly = await row("nightly");
  expect(within(nightly).getByRole("link", { name: "nightly" })).toHaveAttribute(
    "href", `/tasks/workflows/${WF}/runs/r-mac-nightly`,
  );
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
  expect(within(nightly).queryByText(/no report from the workflow/)).not.toBeInTheDocument();
  // With no records the page can't say what a press would do, so it offers none.
  expect(within(nightly).queryByRole("button")).not.toBeInTheDocument();

  made.answer = doc({ runs: [record("nightly")] });
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));

  expect(await within(nightly).findByText("Waiting")).toBeInTheDocument();
  expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
});

it("keeps what it showed when a later re-read fails, and says so", async () => {
  app();
  const made = service(doc({ runs: [record("nightly")] }));
  renderPage();
  const nightly = await refinedRow("nightly");
  made.answer = { status: 503, body: {} };
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByText("Could not refresh refinement results.")).toBeInTheDocument();
  expect(within(nightly).getByText("Waiting")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
});

it("says there is no finished run, and lists no run still going", async () => {
  app({ runs: [run("mac", "live", { ended_at: null })] });
  service(doc({ lanes: [] , workflows: [] }));
  renderPage();
  expect(await screen.findByText("No finished runs yet.")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "live" })).not.toBeInTheDocument();
});

it("offers Show more, not that there is no finished run, while older runs are unread", async () => {
  const { runs } = app();
  runs.mockImplementation(async (_id, before) =>
    before
      ? [run("mac", "old")]
      : Array.from({ length: 50 }, (_, index) => run("mac", `live ${index}`, { ended_at: null })),
  );
  service();
  renderPage();
  const more = await screen.findByRole("button", { name: "Show more" });
  expect(screen.queryByText("No finished runs yet.")).not.toBeInTheDocument();
  await userEvent.click(more);
  expect(await row("old")).toBeInTheDocument();
});

it("says there are no records, and gives the runs no status, for a workflow the service holds nothing about", async () => {
  app();
  service(doc({ workflows: [], lanes: [] }));
  renderPage();
  expect(await screen.findByText("No refinement records yet.")).toBeInTheDocument();
  const nightly = await row("nightly");
  expect(within(nightly).queryByText(/no report from the workflow/)).not.toBeInTheDocument();
  expect(within(nightly).queryByText("Waiting")).not.toBeInTheDocument();
});

it("says there is no report of the end of a run the service has no record of, with no status", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "unsent")] });
  service(doc({ runs: [record("nightly")] }));
  renderPage();
  const unsent = await refinedRow("unsent");
  expect(within(unsent).getByText("Trace to Skill has no report from the workflow that this run ended.")).toBeInTheDocument();
  expect(within(unsent).queryByText("Waiting")).not.toBeInTheDocument();
  expect(within(await row("nightly")).queryByText(/no report from the workflow/)).not.toBeInTheDocument();
});

it("shows a waiting run's reason, and which run is next", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "earlier")] });
  service(doc({
    lanes: [lane("mac", { next_run: "f-nightly" })],
    runs: [
      record("nightly", { waiting: { code: "no_target", summary: "No target is set in Loop settings." } }),
      record("earlier"),
    ],
  }));
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(nightly).getByText("Waiting")).toBeInTheDocument();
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
  service(doc({ lanes: [lane("mac", laneOver)], runs: [record("nightly", runOver)] }));
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(nightly).getByText(words)).toBeInTheDocument();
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
  renderPage();
  expect(within(await refinedRow("nightly")).getByText("since 3m ago")).toBeInTheDocument();
  const hand = await row("hand");
  expect(within(hand).getByText("Marked done")).toBeInTheDocument();
  expect(within(hand).getByText("5h ago")).toBeInTheDocument();
});

// Label and tone: working blue, waiting on a person amber, done green, failed red.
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
  renderPage();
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
  renderPage();
  const nightly = await row("nightly");
  expect(await within(nightly).findByText("The build failed.")).toBeInTheDocument();
  expect(within(nightly).getByText("tried again after a failed round")).toBeInTheDocument();
  const earlier = within(nightly).getByText("1 earlier round").closest("details") as HTMLElement;
  expect(earlier).not.toHaveAttribute("open");
  expect(within(earlier).getByText("Plan failed")).toBeInTheDocument();
  expect(within(earlier).getByText("Planning failed.")).toBeInTheDocument();
  expect(within(earlier).queryByText("The build failed.")).not.toBeInTheDocument();
});

it("shows grade counts and trace files that are there, and leaves empty ones out", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "quiet")] });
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
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(nightly).getByText("2 PRs merged · 5 findings")).toBeInTheDocument();
  expect(within(nightly).getByText(/192 trace files/)).toBeInTheDocument();
  const seat = within(nightly).getByRole("row", { name: /builder/ });
  expect(within(seat).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(
    ["builder", "made-up-model", "2", "1", "0", "5", "0", "0", "0", "0"],
  );
  const quiet = await row("quiet");
  expect(within(quiet).queryByRole("table")).not.toBeInTheDocument();
  expect(within(quiet).queryByText(/trace file/)).not.toBeInTheDocument();
  // No summary line at all for a run whose counts are all zero.
  expect(within(quiet).queryByRole("group")).not.toBeInTheDocument();
});

it("says a run's board could not be read, and the workflow what is wrong with it", async () => {
  app();
  service(doc({
    workflows: [workflowRecord({ problem: { code: "manifest", summary: "Its se.toml does not pass the checker." } })],
    runs: [record("nightly", { board: { code: "unread", summary: "Its board could not be read." } })],
  }));
  renderPage();
  expect(await screen.findByText("Its se.toml does not pass the checker.")).toBeInTheDocument();
  expect(within(await row("nightly")).getByText("Its board could not be read.")).toBeInTheDocument();
});

it("gives a run its own lane's record when two lanes share its name", async () => {
  app({ runs: [run("mac", "nightly"), run("ios", "nightly")] });
  service(doc({
    lanes: [lane("mac"), lane("ios", { runs: 7, open: 2 })],
    runs: [record("nightly", { finished: false }), record("nightly", { lane: "ios", refined: true, refined_by: "start" })],
  }));
  renderPage();
  expect(within(await refinedRow("nightly", "mac")).getByText("Being saved")).toBeInTheDocument();
  expect(within(await row("nightly", "ios")).getByText("Skipped: from before the lane was set up")).toBeInTheDocument();
  expect(screen.getByText("7 runs · 2 not refined yet")).toBeInTheDocument();
});

it("lists a lane the service knows that has no finished run loaded, with its counts", async () => {
  app();
  service(doc({ lanes: [lane("mac"), lane("web", { runs: 30, open: 0 })] }));
  renderPage();
  const web = await screen.findByRole("region", { name: "web lane" });
  expect(within(web).getByText("30 runs · 0 not refined yet")).toBeInTheDocument();
});

it("gives someone the workflow is shared with the same statuses and counts", async () => {
  app({ owner: "someone-else" });
  const switched = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: null });
  service(doc(refinedBy("pr_opened")));
  renderPage();
  expect(await within(await row("nightly")).findByText("PR opened")).toBeInTheDocument();
  expect(screen.getByText("12 runs · 3 not refined yet")).toBeInTheDocument();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  // The page's records ask the switch for every reader, and its yes to them makes them no owner.
  await waitFor(() => expect(switched).toHaveResolved());
  expect(screen.queryByRole("link", { name: "Start a refinement" })).toBeNull();
});

it("reads the rounds when the list had cached the workflow without them", async () => {
  app();
  const made = service(doc(refinedBy("building")));
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const listed = { format: 1, workflows: [workflowRecord()], lanes: [{ ...lane("mac"), actions: [] }] };
  client.setQueryData(refinementKeys.workflow(USER, WF), recordsOf([listed as never], WF));
  renderPage(client);
  expect(await within(await row("nightly")).findByText("Building")).toBeInTheDocument();
  expect(made.calls).toEqual([`/refinement/workflows/${WF}`]);
});

it.each([
  [true, 1],
  [false, 0],
])("links the workflow's name on the list to its page only where refinement is set up (%s)", async (setUp, links) => {
  app({ setUp });
  service({ body: [{ format: 1, workflows: [], lanes: [] }] });
  const { Wrapper } = liveWrapper();
  render(<AgentTraces />, { wrapper: Wrapper });
  const card = await screen.findByRole("listitem", { name: "Refactors" });
  await within(card).findByRole("region", { name: "mac lane" });
  const found = within(card).queryAllByRole("link", { name: "Refactors" });
  expect(found).toHaveLength(links);
  if (links) expect(found[0]).toHaveAttribute("href", `/tasks/workflows/${WF}`);
});

it("offers the owner the workflow's settings and each lane's, and someone it is shared with none", async () => {
  app({ runs: [run("a&b", "nightly")] });
  service(doc({ lanes: [lane("a&b")] }));
  const view = renderPage();
  const settings = `/tasks/workflows/${WF}/settings`;
  expect(await screen.findByRole("link", { name: "a&b settings" })).toHaveAttribute("href", `${settings}?lane=a%26b`);
  expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute("href", settings);
  view.unmount();

  app({ runs: [run("a&b", "nightly")], owner: "someone-else" });
  renderPage();
  await row("nightly", "a&b");
  expect(screen.queryByRole("link", { name: /settings/i })).toBeNull();
});

it("sends a run's folder and the newest round it shows, and nothing twice while it waits", async () => {
  app({ runs: [run("mac", "nightly"), run("mac", "unsent")] });
  const made = service(doc({
    runs: [record("nightly", { refined: true, refined_by: "loop", rounds: ["r1"], round: "r1", actions: buttons("Refine again") })],
    rounds: [round("r1", { status: "pr_opened", stages: [] })],
  }));
  let answer: (held: Answer) => void = () => {};
  made.press = new Promise<Answer>((done) => { answer = done; });
  renderPage();
  const unsent = await refinedRow("unsent");
  await userEvent.click(within(unsent).getByRole("button", { name: "Refine this run" }));
  const sending = within(unsent).getByRole("button", { name: "Sending…" });
  expect(sending).toBeDisabled();
  await userEvent.click(sending);
  await userEvent.click(within(await row("nightly")).getByRole("button", { name: "Refine again" }));
  expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/refine`, { lane: "mac", run: "f-unsent", seen: null }],
    [`/refinement/workflows/${WF}/refine`, { lane: "mac", run: "f-nightly", seen: "r1" }],
  ]);
  expect(within(unsent).getByText(/no report from the workflow/)).toBeInTheDocument();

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
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(nightly).getByText("Build failed")).toBeInTheDocument();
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
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(nightly).getByRole("button", { name: "Refine again" })).toBeDisabled();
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
  // The app's word that the press never left it, as `NOT_SENT` in its refinement service.
  [503, "Refinement is unavailable, so nothing was sent. Try again later.", "Refinement is unavailable, so nothing was sent. Try again later."],
  [502, "API is unavailable", NO_ANSWER],
  [0, "", NO_ANSWER],
  [404, "Run not found", "This run was not found."],
])("after a %s to a press says so, reads once more and presses nothing again", async (status, detail, said) => {
  app();
  const made = service(doc({ runs: [record("nightly", { actions: buttons() })] }));
  made.press = { status, body: { detail } };
  renderPage();
  const nightly = await refinedRow("nightly");
  const reads = made.calls.length;
  await userEvent.click(within(nightly).getByRole("button", { name: "Refine this run" }));
  expect((await within(nightly).findByRole("alert")).textContent).toBe(said);
  await waitFor(() => expect(made.calls).toHaveLength(reads + 1));
  expect(made.sent).toHaveLength(1);
  expect(within(nightly).getByRole("button", { name: "Refine this run" })).toBeEnabled();
});

it.each([
  ["Mark as refined", "This run was not found."],
  ["Retry the build", "This round was not found."],
])("after a 404 to %s says what was not found", async (name, said) => {
  app();
  const made = service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1", actions: buttons() })],
    rounds: [round("r1", { status: "build_failed", actions: [action("retry_build", "Retry the build")] })],
  }));
  made.press = { status: 404, body: { detail: "Workflow not found" } };
  renderPage();
  const nightly = await refinedRow("nightly");
  await userEvent.click(within(nightly).getByRole("button", { name }));
  expect(await within(nightly).findByRole("alert")).toHaveTextContent(said);
});

it.each([
  [false, "Mark as refined", true],
  [true, "Mark as not refined", false],
])("marks a run whose refined is %s with the other value", async (refined, name, sent) => {
  app({ runs: [run("mac", "nightly"), run("mac", "unsent")] });
  const made = service(doc({ runs: [record("nightly", { refined, actions: buttons() })] }));
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(await row("unsent")).queryByRole("button", { name: /^Mark/ })).not.toBeInTheDocument();
  await userEvent.click(within(nightly).getByRole("button", { name }));
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/mark`, { lane: "mac", run: "f-nightly", refined: sent }]]);
});

it("offers a failed or unstarted build's button only when it can be pressed, with what it does", async () => {
  app({ runs: [run("mac", "failed"), run("mac", "running"), run("mac", "unstarted")] });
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
  renderPage();
  const failed = await refinedRow("failed");
  expect(within(failed).getByText(again)).toBeInTheDocument();
  expect(within(await row("running")).queryByRole("button")).not.toBeInTheDocument();
  const unstarted = await row("unstarted");
  expect(within(unstarted).getByRole("button", { name: "Start the build" })).toBeEnabled();
  expect(within(unstarted).queryByText(again)).not.toBeInTheDocument();
  await userEvent.click(within(failed).getByRole("button", { name: "Retry the build" }));
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/rounds/r1/build/retry`, undefined]]);
});

// Break: the pull request's button drawn only on the plan page, or saying that a model runs.
it("offers a failed pull request its own button on the run's row, with no model's cost", async () => {
  app({ runs: [run("mac", "nightly")] });
  const made = service(doc({
    runs: [record("nightly", { rounds: ["r1"], round: "r1" })],
    rounds: [round("r1", { status: "pr_failed", actions: [action("retry_pull_request", "Retry the pull request")] })],
  }));
  renderPage();
  const nightly = await refinedRow("nightly");
  expect(within(nightly).getByText("Opening the pull request runs on a new machine. Its time is charged to your balance. No model runs.")).toBeInTheDocument();
  await userEvent.click(within(nightly).getByRole("button", { name: "Retry the pull request" }));
  expect(made.sent).toEqual([[`/refinement/workflows/${WF}/rounds/r1/pull-request/retry`, undefined]]);
});

it.each([
  [false, "No repository is linked."],
  [true, "The linked repository can't be reached."],
])("words a repository it can't use by whether one is linked (%s)", async (linked, words) => {
  app({ linked, runs: [run("mac", "nightly"), run("mac", "built")] });
  const unreachable = { code: "repository", summary: "The linked repository can't be reached." };
  service(doc({
    runs: [record("nightly", { waiting: unreachable }), record("built", { rounds: ["r1"], round: "r1" })],
    rounds: [round("r1", { status: "build_failed", failure: unreachable })],
  }));
  renderPage();
  expect(within(await refinedRow("nightly")).getByText(words)).toBeInTheDocument();
  expect(within(await row("built")).getByText(words)).toBeInTheDocument();
});

// Break: a plan with no way to it from its run, or a link to one no planner has started on.
it("links each round whose planner has started to its plan", async () => {
  app();
  /** A round's steps, with its plan at *plan*. */
  const at = (plan: string) => [stage("plan", 1, plan), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")];
  service(doc({
    runs: [record("nightly", { refined: true, refined_by: "loop", rounds: ["r1", "r2", "r3"], round: "r3" })],
    rounds: [
      round("r1", { status: "plan_failed", stages: at("failed"), created_at: ago(90) }),
      round("r2", { status: "plan_queued", stages: at("waiting"), created_at: ago(60) }),
      round("r3", { status: "planning", stages: at("running"), created_at: ago(30) }),
    ],
  }));
  renderPage();
  const nightly = await row("nightly");
  const links = await within(nightly).findAllByRole("link", { name: "Open the plan" });
  expect(links.map((link) => link.getAttribute("href"))).toEqual([
    `/tasks/workflows/${WF}/rounds/r3`,
    `/tasks/workflows/${WF}/rounds/r1`,
  ]);
});

it("draws nothing that starts a job for an owner whom Settings, Plugins leaves out, and keeps the rest", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: "admins_only" });
  app({ runs: [run("mac", "nightly"), run("mac", "unknown")] });
  const failed = refinedBy("build_failed", {
    stages: [stage("plan", 1, "done"), stage("build", 2, "failed"), stage("pull_request", 3, "waiting")],
    actions: [action("retry_build", "Retry the build")],
  });
  const group = { number: 1, asked: false, picked: [], note: null, waits_for_button: true, done: [], waiting: [], review: [], failed: [], missing: [], last: null };
  service(doc({
    workflows: [workflowRecord({ group, actions: [action("master_now", "Plan the master now"), action("replan", "Plan")] })],
    rounds: failed.rounds,
    runs: [{ ...failed.runs[0], actions: buttons("Refine again") }],
  }));
  renderPage();

  const nightly = within(await refinedRow("nightly"));
  expect(nightly.getByRole("link", { name: "Open the plan" })).toBeVisible();
  expect(nightly.getByRole("button", { name: "Mark as not refined" })).toBeEnabled();
  expect(screen.getByRole("region", { name: "Master plan" })).toBeVisible();
  expect(screen.queryAllByRole("button", { name: /Refine|Retry|Plan the master/ })).toEqual([]);
  expect(screen.queryByRole("link", { name: "Start a refinement" })).toBeNull();
});

it("draws its owner's buttons once an admin lets them in from another tab", async () => {
  const options = { plugin: "", version: "", targets: [] };
  const asked = vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ ...options, refusal: "off" });
  app();
  service(doc({ runs: [record("nightly", { actions: buttons() })] }));
  live.cards = [];
  const view = renderPage();
  await refinedRow("nightly");
  await waitFor(() => expect(asked).toHaveResolved());
  expect(screen.queryByRole("button", { name: "Refine this run" })).toBeNull();

  asked.mockResolvedValue({ ...options, refusal: null });
  live.cards = [{ plugin: "workflow-refinement", launch: "everyone" }];
  view.rerender(<WorkflowPageView workflowId={WF} />);

  expect(await screen.findByRole("button", { name: "Refine this run" })).toBeEnabled();
});

it("turns a lane on and groups it from the workflow's own page", async () => {
  const takes = (name: string, type: string, choices: string[] | null) => [{ name, type, choices, required: true }];
  const off = lane("mac", {
    on: false,
    status: "off",
    actions: [
      action("switch", "On", { input: takes("on", "boolean", null) }),
      action("group", "Grouping", { input: takes("group", "choice", ["on", "review", "off"]) }),
    ],
  });
  app();
  const made = service(doc({ lanes: [off], runs: [record("nightly")] }));
  renderPage();

  const mac = within(await screen.findByRole("region", { name: "mac lane" }));
  await userEvent.click(await mac.findByRole("checkbox", { name: "On" }));
  await userEvent.selectOptions(mac.getByRole("combobox", { name: "Grouping" }), "review");

  await waitFor(() => expect(made.sent).toEqual([
    [`/refinement/workflows/${WF}/switch`, { lane: "mac", on: true }],
    [`/refinement/workflows/${WF}/settings/group`, { value: "review", lane: "mac" }],
  ]));
});

it("hides the lanes that are off from the page too, but not one with a run still going", async () => {
  app({ runs: [run("mac", "nightly"), run("linux", "nightly"), run("linux", "going", { ended_at: null })] });
  service(doc({
    workflows: [workflowRecord({ hide_off: true })],
    lanes: [lane("mac", { on: false, status: "off" }), lane("linux", { on: false, status: "off" })],
  }));
  renderPage();

  expect(await screen.findByRole("checkbox", { name: "Hide the lanes that are off" })).toBeChecked();
  expect(screen.getByRole("region", { name: "linux lane" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "mac lane" })).not.toBeInTheDocument();
});
