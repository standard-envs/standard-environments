import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowLaneView } from "./lane-page";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

function workflowRecord(over: Record<string, unknown> = {}) {
  return {
    id: WF, name: "Rex Agent Teams", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 1, runs: 1, open: 1,
    master_due: false, hide_off: false, group: null, actions: [], ...over,
  };
}

function laneRecord(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "off", status: "waiting", runs: 12, open: 3, next_run: null, latest: null,
    actions: [], ...over,
  };
}

function record(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, lane: "control-plane", name: `f-${name}`, started_at: ago(200), saved_at: ago(190), finished: true,
    trace_files: 0, refined: false, refined_by: null, refined_at: null, importing_since: null, waiting: null,
    outcomes: null, board: null, rounds: [], round: null, actions: [], ...over,
  };
}

function stage(label: string, position: number, status: string, started?: string, ended?: string) {
  return { label, position, status, started_at: started ?? null, ended_at: ended ?? null };
}

function round(id: string, over: Record<string, unknown> = {}) {
  return {
    id, kind: "lane", workflow: WF, lane: "control-plane", run: "f-nightly", created_at: ago(40), status: "planning",
    grouped: false, retry_of: null, group: null, sources: [],
    agent: { cli: "claude", model: "made-up-model", effort: "high", own_login: false },
    stages: [stage("plan", 1, "running", ago(40)), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")],
    failure: null, actions: [], ...over,
  };
}

function tally(over: Record<string, number> = {}) {
  return { outcome: 0, round: 0, finding: 0, reopen: 0, regression: 0, mistake: 0, wrong: 0, ...over };
}

function refinedBy(status: string, over: Record<string, unknown> = {}) {
  return {
    runs: [record("nightly", { refined: true, refined_by: "loop", refined_at: ago(40), rounds: ["r1"], round: "r1" })],
    rounds: [round("r1", { status, ...over })],
  };
}

function action(id: string, label: string, over: Record<string, unknown> = {}) {
  return { id, label, enabled: true, why_not: null, input: [], ...over };
}

function buttons(refine = "Refine this run") {
  return [action("refine", refine), action("mark_refined", "Refined")];
}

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

function service(answer: Answer = doc()) {
  const made = {
    answer,
    calls: [] as string[],
    sent: [] as [string, unknown][],
    press: null as Answer | Promise<Answer> | null,
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (!path.startsWith("/refinement/")) throw new Error(`unexpected fetch ${String(input)}`);
    if ((init?.method ?? "GET") === "POST") {
      made.sent.push([path, init?.body ? JSON.parse(String(init.body)) : undefined]);
      const reply = made.press ? await made.press : made.answer;
      if (reply.status === 0) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(reply.body), { status: reply.status ?? 200 });
    }
    made.calls.push(path);
    return new Response(JSON.stringify(made.answer.body), { status: made.answer.status ?? 200 });
  }));
  return made;
}

function setup({
  lane = "control-plane",
  owner = USER,
  setUp = false,
  linked = false,
  runs = [makeLaneRun("r-1", "nightly")],
}: {
  lane?: string;
  owner?: string;
  setUp?: boolean;
  linked?: boolean;
  runs?: WorkflowRun[];
} = {}) {
  const folder = { folder_id: WF, owner_id: owner, name: "Rex Agent Teams", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    ...folder,
    groups: [],
    refinement: setUp ? { repository: linked ? ({} as never) : null } : null,
  });
  const fetchRuns = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs);
  const { Wrapper } = liveWrapper();
  const rendered = render(<WorkflowLaneView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
  return { fetchRuns, rendered };
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("renders crumbs, dated runs, End run for open owned runs, and no off-state controls when refinement is off", async () => {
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
  expect(screen.queryByRole("link", { name: "Settings" })).toBeNull();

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
  expect(made.calls).toEqual([]);

  await waitFor(() => expect(streamSubjects()).toContain(`trace_folder:${WF}`));
  expect(streamSubjects()).not.toContain(`gateway_calls:${USER}`);
  expect(streamSubjects()).not.toContain("trace_run:r-open");
  expect(streamSubjects()).not.toContain("trace_run:r-done");
});

it("hides End run and Settings from a shared reader even when refinement is on", async () => {
  service(doc(refinedBy("pr_opened")));
  setup({
    owner: "someone-else",
    setUp: true,
    runs: [makeLaneRun("r-open", "live-run", { ended_at: null })],
  });

  const live = await screen.findByRole("listitem", { name: "live-run" });
  expect(within(live).queryByRole("button", { name: "End run" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Settings" })).toBeNull();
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

  made.answer = doc(refinedBy("pr_opened"));
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  expect(await within(nightly).findByText("PR opened")).toBeInTheDocument();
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
  expect(within(unsent).getByText("Trace to Skill has no report from the workflow that this run ended.")).toBeInTheDocument();

  const live = screen.getByRole("listitem", { name: "live" });
  expect(within(live).queryByText(/no report from the workflow/)).not.toBeInTheDocument();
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
