import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import * as plugins from "@/data/plugin-settings-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowLaneView } from "./lanes/[lane]/lane-page";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const STARTED = "2026-12-26T02:00:00Z";
const ENDED = "2026-12-26T03:30:00Z";
const UPDATED = "2026-12-26T03:45:00Z";
const ORIGINAL_RESOLVED_OPTIONS = Intl.DateTimeFormat.prototype.resolvedOptions;

const live = vi.hoisted(() => ({ cards: undefined as object[] | undefined }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  useZeroPluginCards: (enabled: boolean) => (enabled ? live.cards : undefined),
}));

/** Pin `Intl.DateTimeFormat().resolvedOptions().timeZone` while keeping real ICU formatting. */
function pinTimeZone(timeZone: string) {
  vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockImplementation(
    function (this: Intl.DateTimeFormat) {
      return { ...ORIGINAL_RESOLVED_OPTIONS.call(this), timeZone };
    },
  );
}

/** Build a workflow record for level 3 run row tests. */
function workflowRecord() {
  return {
    id: WF, name: "Rex Agent Teams", status: "idle", own: true, problem: null,
    lanes: 2, lanes_on: 2, runs: 2, open: 1, master_due: false, hide_off: false,
    group: null, actions: [],
  };
}

/** Build a lane record matching the refinement service schema. */
function laneRecord(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "off", status: "waiting",
    runs: 1, open: 1, next_run: null, latest: null, actions: [], ...over,
  };
}

/** Build a run record; omit `saved_at` when `withSavedAt` is false to mimic older payloads. */
function runRecord(
  name: string,
  { lane = "control-plane", withSavedAt = true, ...over }: Record<string, unknown> & {
    lane?: string;
    withSavedAt?: boolean;
  } = {},
) {
  return {
    workflow: WF, lane, name: `f-${name}`,
    ...(withSavedAt ? { saved_at: "2026-12-26T03:30:00.000000+00:00" } : {}),
    finished: true, trace_files: 2, refined: false, refined_by: null, refined_at: null,
    importing_since: null, waiting: null, outcomes: null, board: null,
    rounds: [], round: null, actions: [], ...over,
  };
}

/** Build one round record for stale synthetic status checks. */
function roundRecord(id: string, over: Record<string, unknown> = {}) {
  return {
    id, kind: "lane", workflow: WF, lane: "control-plane", run: "f-nightly",
    created_at: "2026-12-26T03:35:00Z", status: "plan_ready", grouped: false,
    retry_of: null, group: null, sources: [],
    agent: { cli: "agy", model: "example-model", effort: "high", own_login: false },
    stages: [
      { label: "plan", position: 1, status: "done", started_at: ENDED, ended_at: "2026-12-26T03:35:00Z" },
      { label: "build", position: 2, status: "waiting", started_at: null, ended_at: null },
      { label: "pull_request", position: 3, status: "waiting", started_at: null, ended_at: null },
    ],
    failure: null, actions: [], ...over,
  };
}

/** Build one app workflow run row. */
function makeRun(id: string, name: string, over: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: id, workflow_id: WF, lane: "control-plane", folder: `f-${name}`, name,
    source_url: null, started_at: STARTED, last_event_at: ENDED, ended_at: ENDED,
    session_count: 1, step_count: 3, total_tokens: 900, estimated_cost_usd: null, ...over,
  };
}

/** Stub `/refinement/` fetch calls and record every requested path. */
function stubRefinement(body: unknown, status = 200) {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input);
    const path = url.replace(/^.*?(\/(?:refinement|workflows)\/)/, "$1");
    calls.push(path);
    if (path.includes("/staged-settings")) {
      return new Response(JSON.stringify({ settings: [] }), { status: 200 });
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
    return new Response(JSON.stringify(body), { status });
  }));
  return calls;
}

/** Build a refinement detail document envelope. */
function detailDoc(over: { workflows?: unknown[]; lanes?: unknown[]; runs?: unknown[]; rounds?: unknown[] } = {}) {
  return {
    format: 1, workflows: [workflowRecord()], lanes: [laneRecord("control-plane")],
    runs: [], rounds: [], ...over,
  };
}

/** Mount `WorkflowLaneView` with stubbed folder and lane run reads. */
function mountLane({
  owner = USER,
  setUp = true,
  lane = "control-plane",
  runs = [makeRun("r-1", "nightly")],
}: {
  owner?: string;
  setUp?: boolean;
  lane?: string;
  runs?: WorkflowRun[];
} = {}) {
  const folder = { folder_id: WF, owner_id: owner, name: "Rex Agent Teams", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    ...folder,
    groups: [],
    refinement: setUp ? { repository: null, lane_repositories: new Map() } : null,
  });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue(runs);
  const fetchDetail = vi.spyOn(runsApi, "fetchWorkflowRun");
  const { Wrapper } = liveWrapper();
  render(<WorkflowLaneView workflowId={WF} lane={lane} />, { wrapper: Wrapper });
  return { fetchDetail };
}

beforeEach(() => {
  installFakeEventSource();
  vi.spyOn(plugins, "fetchOwnPluginPicks").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  live.cards = undefined;
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("normal producer-shaped fixtures", () => {
  it("opens logs for the matched lane and run folder only on click", async () => {
    const calls = stubRefinement(detailDoc({ runs: [runRecord("nightly")] }));
    mountLane({ runs: [makeRun("r-1", "nightly"), makeRun("r-2", "another")] });
    await screen.findByText("Waiting");
    expect(calls.some((path) => path.includes("/refinement-logs"))).toBe(false);
    const button = screen.getByRole("button", { name: "Logs" });
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({
      format: 1, refinement_logs: { progress: [], activity: [] },
    }));
    await userEvent.click(button);
    expect(await screen.findByText("No logs recorded yet.")).toBeVisible();
    expect(fetch).toHaveBeenCalledWith(`/api/ge/refinement/workflows/${WF}/refinement-logs?lane=control-plane&run=f-nightly`, expect.anything());
  });

  it.each([false, true])("shows workflow outcomes first with refinement set up %s", async (setUp) => {
    const counts = { outcome: 2, round: 0, finding: 1, reopen: 0, regression: 0, mistake: 0, wrong: 0 };
    const outcomes = { counts, seats: [{ ...counts, seat: "dev", models: ["m"], pr_rounds: 3 }] };
    const other = { counts: { ...counts, outcome: 5 }, seats: [] };
    stubRefinement(detailDoc({ runs: [runRecord("nightly", { outcomes: other })] }));
    mountLane({ setUp, runs: [makeRun("r-1", "nightly", { outcomes })] });
    const row = within(await screen.findByRole("listitem", { name: "nightly" }));
    if (setUp) expect(await row.findByText(/2 trace files/)).toBeVisible();
    expect(row.queryByText(/5 PRs merged/)).toBeNull();
    await userEvent.click(row.getByText("2 PRs merged · 1 finding"));
    expect(row.getByRole("cell", { name: "dev" })).toBeVisible();
    expect(row.getByRole("cell", { name: "3" })).toBeVisible();
  });

  it("shows duration, sessions, tokens, and costs on the row and keeps full timestamps in Usage", async () => {
    pinTimeZone("America/New_York");
    stubRefinement(detailDoc({ runs: [runRecord("nightly")] }));
    mountLane({ runs: [makeRun("r-1", "nightly", {
      session_count: 50, total_tokens: 684384127,
      gateway_cost: {
        cost_usd: 0.42, cost_usd_known: 1, call_count: 2,
        unmatched_session_count: 1, unmatched_estimated_cost_usd: 0.1,
      },
    })] });

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Waiting")).toBeVisible();
    expect(within(row).getByText("Dec 25, 22:30")).toBeVisible();
    expect(within(row).getByRole("link", { name: "nightly" })).toBeVisible();
    expect(within(row).getByText(/2 trace files/)).toBeVisible();
    expect(within(row).getByText(/1:30:00/)).toBeVisible();
    expect(within(row).getByText(/50 sessions/)).toBeVisible();
    expect(within(row).getByText(/684,384,127 tokens/)).toBeVisible();
    expect(within(row).getByText(/gateway \$0.42 known \(1\/2 calls\)/)).toBeVisible();
    expect(within(row).getByText(/estimated \$0.10/)).toBeVisible();
    const summary = within(row).getByText("Usage");
    const details = summary.closest("details");
    expect(details).not.toHaveAttribute("open");
    expect(within(row).getByText(/2026-12-25 22:30 EST/)).not.toBeVisible();
    await userEvent.click(summary);
    expect(details).toHaveAttribute("open");
    expect(within(row).getByText(/2026-12-25 22:30 EST/)).toBeVisible();
  });

  it("distinguishes zero usage from missing usage for shared readers", async () => {
    stubRefinement(detailDoc());
    mountLane({ owner: "someone-else", runs: [
      makeRun("zero", "zero", { session_count: 0, total_tokens: 0, estimated_cost_usd: 0 }),
      makeRun("missing", "missing", { session_count: 0, total_tokens: null, estimated_cost_usd: null }),
    ] });

    const zero = await screen.findByRole("listitem", { name: "zero" });
    const missing = await screen.findByRole("listitem", { name: "missing" });
    expect(zero).toHaveTextContent("1:30:00 · 0 sessions · 0 tokens · estimated $0.00");
    expect(missing).toHaveTextContent("1:30:00 · 0 sessions");
    expect(missing).not.toHaveTextContent("tokens");
    expect(missing).not.toHaveTextContent("estimated");
    expect(within(zero).queryByRole("button")).toBeNull();
  });

  it("shows partial cost session coverage on lane run rows when only some sessions are priced", async () => {
    stubRefinement(detailDoc());
    mountLane({
      owner: "someone-else",
      runs: [
        makeRun("partial", "partial", {
          session_count: 5,
          total_sessions: 5,
          priced_sessions: 3,
          total_tokens: 4200,
          estimated_cost_usd: 1.25,
        }),
        makeRun("full", "full", {
          session_count: 2,
          total_sessions: 2,
          priced_sessions: 2,
          total_tokens: 1800,
          estimated_cost_usd: 0.5,
        }),
      ],
    });

    const partial = await screen.findByRole("listitem", { name: "partial" });
    expect(partial).toHaveTextContent("1:30:00 · 5 sessions · 4,200 tokens · estimated $1.25 (3 of 5 sessions priced)");
    const full = screen.getByRole("listitem", { name: "full" });
    expect(full).toHaveTextContent("1:30:00 · 2 sessions · 1,800 tokens · estimated $0.50");
    expect(full).not.toHaveTextContent("sessions priced");
  });

  it("omits duration on the row when timestamps are reversed or invalid", async () => {
    stubRefinement(detailDoc());
    mountLane({ owner: "someone-else", runs: [
      makeRun("bad", "bad", { started_at: ENDED, ended_at: STARTED, session_count: 2, total_tokens: 500 }),
    ] });

    const bad = await screen.findByRole("listitem", { name: "bad" });
    expect(within(bad).getByText("2 sessions · 500 tokens")).toBeVisible();
    expect(bad).not.toHaveTextContent(/NaN|-\d+:\d+/);
  });

  it.each([
    ["UTC", "Dec 26, 03:30"],
    ["America/New_York", "Dec 25, 22:30"],
    ["America/Los_Angeles", "Dec 25, 19:30"],
  ])("shows literal saved timestamp in %s, replaces Waiting with one Next to refine, and skips early trace reads", async (zone, expected) => {
    pinTimeZone(zone);
    const calls = stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
      runs: [runRecord("nightly", { waiting: { code: "no_target", summary: "No target is set in Loop settings." } })],
    }));
    const { fetchDetail } = mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Next to refine")).toBeInTheDocument();
    expect(within(row).getAllByText("Next to refine")).toHaveLength(1);
    expect(within(row).queryByText("Waiting")).toBeNull();
    expect(within(row).getByText("No target is set in Loop settings.")).toBeInTheDocument();
    expect(within(row).queryByRole("link", { name: "Target" })).toBeNull();

    const stamp = within(row).getByText(expected);
    expect(stamp.tagName).toBe("TIME");
    expect(stamp).toHaveAttribute("datetime", ENDED);
    expect(within(row).queryByText(/\bended .* ago\b/)).toBeNull();

    await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
    expect(fetchDetail).not.toHaveBeenCalled();
    expect(calls.some((path) => path.includes("/runs/"))).toBe(false);
    expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
  });

  it("shows when a non-repository refusal was tried, with no Target link", async () => {
    const when = new Date(Date.now() - 3_600_000).toISOString();
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
      runs: [runRecord("nightly", { waiting: { code: "balance", summary: "Your balance is too low to start a machine.", last_attempt: when } })],
    }));
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Your balance is too low to start a machine.")).toBeInTheDocument();
    expect(within(row).getByText("1h ago")).toBeInTheDocument();
    expect(within(row).queryByRole("link", { name: "Target" })).toBeNull();
  });

  it("shows a repository refusal in place of Next to refine, with its attempt and a Target link", async () => {
    const when = new Date(Date.now() - 3_600_000).toISOString();
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
      runs: [runRecord("nightly", {
        waiting: { code: "no_repository", summary: "No repository is linked. Link one, then retry.", last_attempt: when },
      })],
    }));
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    const chip = await within(row).findByText("No repository is linked. Link one, then retry.");
    expect(chip.className).toContain("warn");
    expect(chip.className).toContain("whitespace-normal");
    expect(within(row).queryByText("Next to refine")).toBeNull();
    expect(within(row).queryByText("Waiting")).toBeNull();
    expect(within(row).getByText("1h ago")).toBeInTheDocument();
    const link = within(row).getByRole("link", { name: "Target" });
    expect(link).toHaveAttribute("href", `/tasks/workflows/${WF}/settings?lane=control-plane`);
  });

  it("keeps the refusal's reason when the lane is off and the chip says so", async () => {
    const when = new Date(Date.now() - 3_600_000).toISOString();
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { on: false })],
      runs: [runRecord("nightly", {
        waiting: { code: "disconnected", summary: "The linked repository was disconnected. Link it again, then retry.", last_attempt: when },
      })],
    }));
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Lane off")).toBeInTheDocument();
    expect(within(row).getByText("The linked repository was disconnected. Link it again, then retry.")).toBeInTheDocument();
    expect(within(row).getByText("1h ago")).toBeInTheDocument();
  });

  it("keeps a repository refusal from a shared reader, with no Target link", async () => {
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
      runs: [runRecord("nightly", { waiting: { code: "no_access", summary: "The linked repository can't be read. Check its access, then retry." } })],
    }));
    mountLane({ owner: "someone-else" });

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("The linked repository can't be read. Check its access, then retry.")).toBeInTheDocument();
    expect(within(row).queryByRole("link", { name: "Target" })).toBeNull();
  });

  it("shows Waiting once and no Next to refine on a non-selected waiting run", async () => {
    pinTimeZone("America/New_York");
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-other" })],
      runs: [runRecord("nightly")],
    }));
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Waiting")).toBeInTheDocument();
    expect(within(row).getAllByText("Waiting")).toHaveLength(1);
    expect(within(row).queryByText("Next to refine")).toBeNull();
    const stamp = within(row).getByText("Dec 25, 22:30");
    expect(stamp).toHaveAttribute("datetime", ENDED);
  });

  it("preserves open running run date, chip, updated timestamp, and owner-only End run", async () => {
    pinTimeZone("America/Los_Angeles");
    stubRefinement(detailDoc());
    mountLane({
      runs: [makeRun("r-open", "live-run", { started_at: STARTED, ended_at: null, last_event_at: UPDATED })],
    });

    const row = await screen.findByRole("listitem", { name: "live-run" });
    expect(within(row).getByText("2026-12-25")).toBeInTheDocument();
    expect(within(row).getByText("running")).toBeInTheDocument();
    expect(within(row).getByText(/1:45:00/)).toBeVisible();
    expect(within(row).getByText(/updated 2026-12-25 19:45 PST/)).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: "End run" })).toBeInTheDocument();
    expect(within(row).queryByText("Next to refine")).toBeNull();
    expect(within(row).queryByText("Waiting")).toBeNull();

    cleanup();
    mountLane({
      owner: "someone-else",
      runs: [makeRun("r-open", "live-run", { started_at: STARTED, ended_at: null, last_event_at: UPDATED })],
    });
    const sharedRow = await screen.findByRole("listitem", { name: "live-run" });
    expect(within(sharedRow).getByText("running")).toBeInTheDocument();
    expect(within(sharedRow).queryByRole("button", { name: "End run" })).toBeNull();
  });

  it("shows the same saved timestamp and single Next to refine badge to a shared reader without actions", async () => {
    pinTimeZone("UTC");
    const calls = stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
      runs: [runRecord("nightly")],
    }));
    mountLane({ owner: "someone-else" });

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Next to refine")).toBeInTheDocument();
    expect(within(row).queryByText("Waiting")).toBeNull();
    expect(within(row).getByText("Dec 26, 03:30")).toHaveAttribute("datetime", ENDED);
    expect(within(row).queryByRole("button")).toBeNull();
    expect(calls.some((path) => path.includes("/refinement-logs"))).toBe(false);
  });

  it("matches next_run and status strictly to the viewed lane when two lanes share a folder name", async () => {
    pinTimeZone("UTC");
    stubRefinement(detailDoc({
      lanes: [
        laneRecord("control-plane", { next_run: null }),
        laneRecord("ios", { next_run: "f-nightly" }),
      ],
      runs: [
        runRecord("nightly", { lane: "control-plane" }),
        runRecord("nightly", { lane: "ios", refined: true, refined_by: "start" }),
      ],
    }));
    mountLane({ lane: "control-plane" });

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Waiting")).toBeInTheDocument();
    expect(within(row).queryByText("Next to refine")).toBeNull();
    expect(within(row).queryByText("Before loop · skipped")).toBeNull();

    cleanup();
    stubRefinement(detailDoc({
      lanes: [
        laneRecord("control-plane", { next_run: "f-nightly" }),
        laneRecord("ios", { next_run: null }),
      ],
      runs: [
        runRecord("nightly", { lane: "control-plane" }),
        runRecord("nightly", { lane: "ios", refined: true, refined_by: "start" }),
      ],
    }));
    mountLane({ lane: "control-plane" });

    const selected = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(selected).findByText("Next to refine")).toBeInTheDocument();
    expect(within(selected).queryByText("Waiting")).toBeNull();
    expect(within(selected).queryByText("Before loop · skipped")).toBeNull();
  });

  it.each([
    ["older response omitting saved_at", false, undefined],
    ["current response matching ended_at", true, "2026-12-26T03:30:00.000000+00:00"],
    ["reopened run where saved_at predates ended_at", true, "2026-12-25T01:15:00.000000+00:00"],
  ])("renders app ended_at on %s", async (_label, withSavedAt, savedAt) => {
    pinTimeZone("America/New_York");
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly" })],
      runs: [runRecord("nightly", withSavedAt ? { saved_at: savedAt } : { withSavedAt: false })],
    }));
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText("Next to refine")).toBeInTheDocument();
    expect(within(row).queryByText("Waiting")).toBeNull();
    const stamp = within(row).getByText("Dec 25, 22:30");
    expect(stamp).toHaveAttribute("datetime", ENDED);
    expect(within(row).queryByText("2026-12-24 20:15 EST")).toBeNull();
  });

  it("shows app ended_at with no refinement requests or badges when the service is missing", async () => {
    pinTimeZone("America/New_York");
    const calls = stubRefinement(detailDoc());
    const { fetchDetail } = mountLane({ setUp: false });

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(within(row).getByText("Dec 25, 22:30")).toHaveAttribute("datetime", ENDED);
    expect(within(row).queryByText(/\bended .* ago\b/)).toBeNull();
    expect(within(row).queryByText("Waiting")).toBeNull();
    expect(within(row).queryByText("Next to refine")).toBeNull();
    await waitFor(() =>
      expect(new Set(calls)).toEqual(
        new Set([
          `/refinement/workflows/${WF}/database`,
          `/refinement/workflows/${WF}/staged-settings?lane=control-plane`,
          `/refinement/workflows/${WF}/credentials?lane=control-plane`,
        ]),
      ),
    );
    expect(fetchDetail).not.toHaveBeenCalled();
    expect(streamSubjects().some((subject) => subject.startsWith("trace_run:"))).toBe(false);
  });

  it.each([
    ["503 outage", 503, { detail: "Refinement is unavailable. Try again later." }],
    ["unseen workflow", 200, detailDoc({ workflows: [], lanes: [], runs: [] })],
  ])("shows app ended_at with no status badge on %s", async (_label, status, body) => {
    pinTimeZone("UTC");
    stubRefinement(body, status);
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
    expect(within(row).getByText("Dec 26, 03:30")).toHaveAttribute("datetime", ENDED);
    expect(within(row).queryByText(/\bended .* ago\b/)).toBeNull();
    expect(within(row).queryByText("Waiting")).toBeNull();
    expect(within(row).queryByText("Next to refine")).toBeNull();
  });
});

describe("stale synthetic combinations with next_run set", () => {
  it.each([
    ["Importing the run's traces", {}, { importing_since: "2026-12-26T03:31:00Z" }, []],
    ["Plan ready for review", {}, { refined: true, refined_by: "loop", rounds: ["rd-1"], round: "rd-1" }, [roundRecord("rd-1")]],
    ["Before loop · skipped", {}, { refined: true, refined_by: "start" }, []],
    ["Marked done", {}, { refined: true, refined_by: "user", refined_at: "2026-12-26T03:32:00Z" }, []],
    ["Being saved", {}, { finished: false }, []],
    ["Lane off", { on: false }, {}, []],
  ])("preserves %s without showing Next to refine or Waiting", async (expectedBadge, laneOver, runOver, rounds) => {
    pinTimeZone("UTC");
    stubRefinement(detailDoc({
      lanes: [laneRecord("control-plane", { next_run: "f-nightly", ...laneOver })],
      runs: [runRecord("nightly", runOver)],
      rounds,
    }));
    mountLane();

    const row = await screen.findByRole("listitem", { name: "nightly" });
    expect(await within(row).findByText(expectedBadge)).toBeInTheDocument();
    expect(within(row).queryByText("Next to refine")).toBeNull();
    expect(within(row).queryByText("Waiting")).toBeNull();
  });
});

it("shows Batch details separately for an importing run and a different run's build", async () => {
  stubRefinement(detailDoc({
    runs: [
      runRecord("incoming", { importing_since: ENDED, launch_phase: "SCHEDULED" }),
      runRecord("nightly", { round: "r-2", rounds: ["r-2"] }),
    ],
    rounds: [roundRecord("r-2", { status: "building", launch_phase: "RUNNING", pid: 42 })],
  }));
  mountLane({ runs: [makeRun("a", "incoming"), makeRun("b", "nightly")] });
  await screen.findByText("Building");
  const incoming = within(screen.getByRole("listitem", { name: "incoming" }));
  expect(incoming.getByText("Importing the run's traces")).toBeVisible();
  expect(incoming.getByText("Batch · Scheduled")).toBeVisible();
  expect(within(screen.getByRole("listitem", { name: "nightly" })).getByText("Batch · Running · PID 42")).toBeVisible();
});

it("uses neutral title and disclosure styling, uniform h-8 actions with primary Refine, tinted callouts, and right-aligned tabular grade cells", async () => {
  const counts = { outcome: 2, round: 1, finding: 3, reopen: 0, regression: 0, mistake: 0, wrong: 0 };
  const outcomes = { counts, seats: [{ ...counts, seat: "builder", models: ["example-model"], pr_rounds: 2 }] };
  const when = new Date(Date.now() - 3_600_000).toISOString();
  stubRefinement(detailDoc({
    lanes: [laneRecord("control-plane", { next_run: "f-enabled" })],
    runs: [
      runRecord("enabled", {
        actions: [
          { id: "refine", label: "Refine this run", enabled: true, why_not: null, input: [] },
          { id: "mark_refined", label: "Refined", enabled: true, why_not: null, input: [] },
        ],
        waiting: { code: "no_repository", summary: "No repository is linked. Link one, then retry.", last_attempt: when },
        board: { code: "unread", summary: "Its board could not be read." },
      }),
      runRecord("blocked", {
        actions: [
          { id: "refine", label: "Refine this run", enabled: false, why_not: "Already running", input: [] },
          { id: "mark_refined", label: "Refined", enabled: true, why_not: null, input: [] },
        ],
      }),
    ],
  }));
  mountLane({
    runs: [
      makeRun("r-1", "enabled", { outcomes }),
      makeRun("r-2", "blocked"),
    ],
  });

  const enabled = within(await screen.findByRole("listitem", { name: "enabled" }));
  const refineEnabled = await enabled.findByRole("button", { name: "Refine this run" });
  const markEnabled = enabled.getByRole("button", { name: "Mark as refined" });
  const logsEnabled = enabled.getByRole("button", { name: "Logs" });
  expect(refineEnabled).toHaveClass("button-primary", "h-8");
  expect(markEnabled).toHaveClass("button-secondary", "h-8");
  expect(logsEnabled).toHaveClass("button-secondary", "h-8");

  const title = enabled.getByRole("link", { name: "enabled" });
  expect(title).toHaveClass("text-text");
  expect(title).not.toHaveClass("text-accent");

  const usageSummary = enabled.getByText("Usage");
  expect(usageSummary).not.toHaveClass("text-accent");

  const targetLink = enabled.getByRole("link", { name: "Target" });
  expect(targetLink.closest("p")).toHaveClass("bg-warn-dim", "border-warn/40");
  expect(enabled.getByText("Its board could not be read.")).toHaveClass("bg-err-dim", "border-err/40");

  await userEvent.click(enabled.getByText("2 PRs merged · 1 review round recorded · 3 findings"));
  const seatRow = enabled.getByRole("row", { name: /builder/ });
  const cells = within(seatRow).getAllByRole("cell");
  for (const numericCell of cells.slice(2)) {
    expect(numericCell).toHaveClass("tabular-nums", "text-right");
  }

  const blocked = within(screen.getByRole("listitem", { name: "blocked" }));
  const refineDisabled = blocked.getByRole("button", { name: "Refine this run" });
  expect(refineDisabled).toBeDisabled();
  expect(refineDisabled).toHaveClass("button-secondary", "h-8");
  expect(refineDisabled).not.toHaveClass("button-primary");
});
