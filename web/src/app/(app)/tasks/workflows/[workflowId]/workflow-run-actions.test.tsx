import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import { useWorkflowRecords } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import { pressFailure } from "./workflow-run-actions";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

import { WorkflowPageRun } from "./workflow-page-run";

const WORKFLOW = "11111111-1111-4111-8111-111111111111";
const USER = PRESETS.contributor.userId;
const RUN = "nightly";
const PATH = `/refinement/workflows/${WORKFLOW}`;
const OLDER = "run-ffffffffffffffff";
const LATEST = "run-aaaaaaaaaaaaaaaa";
const OTHER = "run-bbbbbbbbbbbbbbbb";
const NEWER = "run-cccccccccccccccc";
const START = "2026-12-01T10:00:00Z";
const END = "2026-12-01T11:00:00Z";
const STALE = "a newer round of this run was started since you opened this page";

const appRun: WorkflowRun = {
  workflow_id: WORKFLOW, run_id: "11111111-1111-4111-8111-111111111112",
  lane: "web", folder: RUN, name: RUN, source_url: null,
  started_at: START, ended_at: END, last_event_at: END,
  session_count: 1, step_count: 1, total_tokens: 0, estimated_cost_usd: null,
};

/** A finished run as the refinement service returns it. */
function runRecord(lane: string, history: string[], pointer: string | null, whyNot: string | null = null) {
  return {
    workflow: WORKFLOW, lane, name: RUN, importing_since: null, waiting: null,
    round: pointer, rounds: history, finished: true, trace_files: 1,
    refined: pointer !== null, refined_by: pointer ? "loop" : null, refined_at: pointer ? END : null,
    outcomes: null, board: null,
    actions: [
      { id: "refine", label: pointer ? "Refine again" : "Refine this run", enabled: whyNot === null, why_not: whyNot, input: [] },
      { id: "mark_refined", label: "Refined", enabled: true, why_not: null, input: [] },
    ],
  };
}

/** A completed plan attached to the named lane's run. */
function roundRecord(id: string, lane: string, end: string) {
  return {
    id, kind: "lane", lane, run: RUN, group: null, sources: [], workflow: WORKFLOW,
    status: "plan_ready", created_at: end, retry_of: null,
    agent: { cli: "agy", model: "example-model", effort: "high" },
    stages: [{ label: "plan", status: "done", started_at: START, ended_at: end }],
    failure: null, actions: [],
  };
}

/** Mount a production row with the workflow records query used by its lane page. */
function RunRow({ owned }: { owned: boolean }) {
  const records = useWorkflowRecords(WORKFLOW, USER).data;
  return records ? (
    <ul><WorkflowPageRun run={appRun} records={records} userId={USER} owned={owned} linked /></ul>
  ) : null;
}

/** Stub transport at the app boundary so no click can reach a job or a live service. */
function showRun(
  runs: ReturnType<typeof runRecord>[],
  { afterMark, rounds = [], owned = true, refusal = null }: {
    afterMark?: ReturnType<typeof runRecord>[];
    rounds?: ReturnType<typeof roundRecord>[];
    owned?: boolean;
    refusal?: "off" | null;
  } = {},
) {
  const sent: [string, unknown][] = [];
  let displayed = runs;
  /** Resolve a known app request and capture any press body in memory. */
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url, "http://localhost").pathname.replace(/^\/api\/ge/, "");
    const page = { format: 1, workflows: [], lanes: [], runs: displayed, rounds };
    if (path === "/analyses/launch-options") {
      return Response.json({ plugin: "workflow-refinement", version: "1", targets: [], refusal });
    }
    if (path === PATH && init?.method === "GET") return Response.json(page);
    if (init?.method !== "POST") throw new Error(`Unexpected request: ${path}`);
    sent.push([path, JSON.parse(String(init.body))]);
    if (path === `${PATH}/mark`) {
      displayed = afterMark ?? runs;
      return Response.json({});
    }
    if (path === `${PATH}/refine`) return Response.json({ detail: STALE }, { status: 409 });
    throw new Error(`Unexpected press: ${path}`);
  });
  vi.stubGlobal("fetch", fetch);
  installFakeEventSource();
  setIdentity(PRESETS.contributor);
  const { Wrapper } = liveWrapper();
  render(<RunRow owned={owned} />, { wrapper: Wrapper });
  return sent;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("sends the last round in the marked run's history even when its displayed round is cleared", async () => {
  const history = [OLDER, LATEST];
  const sameFolder = runRecord("docs", [OTHER], OTHER);
  const sent = showRun([sameFolder, runRecord("web", history, LATEST)], {
    afterMark: [sameFolder, runRecord("web", history, null)],
    rounds: [
      roundRecord(OTHER, "docs", "2026-12-01T14:00:00Z"),
      roundRecord(LATEST, "web", "2026-12-01T13:00:00Z"),
      roundRecord(OLDER, "web", "2026-12-01T12:00:00Z"),
    ],
  });
  const user = userEvent.setup();

  await user.click(await screen.findByRole("button", { name: "Mark as not refined" }));
  const refine = await screen.findByRole("button", { name: "Refine this run" });
  expect(screen.getByText("2 earlier rounds")).toBeInTheDocument();
  await user.click(refine);

  expect(sent).toEqual([
    [`${PATH}/mark`, { lane: "web", run: RUN, refined: false }],
    [`${PATH}/refine`, { lane: "web", run: RUN, seen: LATEST }],
  ]);
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "A newer round of this run was started since you opened this page",
  );
});

it.each([
  ["empty history with a displayed round", [runRecord("web", [], LATEST)], "Refine again", LATEST],
  ["empty history and no displayed round", [runRecord("web", [], null)], "Refine this run", null],
  ["unknown run", [runRecord("docs", [NEWER], NEWER)], "Refine this run", null],
] as const)("sends the compatible seen value for %s", async (_state, runs, label, seen) => {
  const sent = showRun([...runs]);

  await userEvent.click(await screen.findByRole("button", { name: label }));

  expect(sent).toEqual([[`${PATH}/refine`, { lane: "web", run: RUN, seen }]]);
});

it("keeps the service's disabled Refine offer for a run with history", async () => {
  const why = "This run's round is still being planned";
  const sent = showRun([runRecord("web", [LATEST], null, why)]);

  const button = await screen.findByRole("button", { name: "Refine this run" });
  expect(button).toBeDisabled();
  expect(screen.getByText(why)).toBeInTheDocument();
  await userEvent.click(button);
  expect(sent).toEqual([]);
});

it("leaves Mark available when the plugin disallows starting a round", async () => {
  const sent = showRun([runRecord("web", [LATEST], null)], { refusal: "off" });

  await userEvent.click(await screen.findByRole("button", { name: "Mark as refined" }));

  expect(screen.queryByRole("button", { name: "Refine this run" })).toBeNull();
  expect(sent).toEqual([[`${PATH}/mark`, { lane: "web", run: RUN, refined: true }]]);
});

it("offers a shared reader no run actions", async () => {
  const sent = showRun([runRecord("web", [LATEST], null)], { owned: false });

  expect(await screen.findByRole("listitem", { name: RUN })).toBeInTheDocument();
  expect(screen.queryByRole("button")).toBeNull();
  expect(sent).toEqual([]);
});

it("preserves HTTP 402 credit refusal messages in pressFailure", () => {
  const message =
    "the organization this launch is billed to has no prepaid credit left; an owner must add credit in Settings → Usage before new work starts";
  expect(pressFailure(new DatasetRequestError(message, 402), "run")).toBe(
    "The organization this launch is billed to has no prepaid credit left; an owner must add credit in Settings → Usage before new work starts",
  );
});
