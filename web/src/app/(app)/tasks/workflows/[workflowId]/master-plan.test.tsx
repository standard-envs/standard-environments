import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as plugins from "@/data/plugin-settings-client";
import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowPageView } from "./workflow-page";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

/** A time *minutes* before now, as the records write one. */
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

// The service's records, with every field its record format requires.
/** A button of a record: on, or off with the service's reason. */
function button(id: string, label: string, why: string | null = null) {
  return { id, label, enabled: why === null, why_not: why, input: [] };
}

/** The group's two buttons, as the service words them. */
function buttons({ now = null as string | null, again = null as string | null } = {}) {
  return [
    button("master_now", "Plan the master now", now),
    button("replan", "Plan the master again from the ticked plans", again),
  ];
}

/** One lane of a group with its round. */
const member = (name: string, id: string) => ({ lane: name, round: id });

/** The group that is gathering. */
function group(over: Record<string, unknown> = {}) {
  return {
    number: 3, done: [], review: [], waiting: [], failed: [], missing: [], picked: [], asked: false,
    waits_for_button: true, note: null, last: null, ...over,
  };
}

/** A grouped lane's record. */
function lane(name: string, over: Record<string, unknown> = {}) {
  return {
    workflow: WF, name, on: true, grouping: "on", status: "waiting", runs: 1, open: 0, next_run: null, latest: null,
    actions: [], ...over,
  };
}

/** One of a round's three steps. */
function stage(label: string, position: number, status: string, ended: string | null = null) {
  return { label, position, status, started_at: null, ended_at: ended };
}

/** A lane's round with a finished plan, created *age* minutes ago. */
function round(id: string, name: string, age = 40, over: Record<string, unknown> = {}) {
  return {
    id, kind: "lane", workflow: WF, lane: name, run: `f-${id}`, created_at: ago(age), status: "plan_in_master",
    grouped: true, retry_of: null, group: null, sources: [],
    agent: { cli: "claude", model: "made-up-model", effort: "high", own_login: false },
    stages: [stage("plan", 1, "done", ago(age - 5)), stage("build", 2, "skipped"), stage("pull_request", 3, "skipped")],
    failure: null, actions: [], ...over,
  };
}

/** A master's round of group *n*, from the lane rounds named. */
function master(id: string, n: number, sources: unknown[], over: Record<string, unknown> = {}) {
  return round(id, "", 20, {
    kind: "master", lane: null, run: null, grouped: false, status: "plan_ready", group: n, sources,
    stages: [stage("plan", 1, "done", ago(15)), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")],
    ...over,
  });
}

interface Shape {
  group?: unknown;
  actions?: unknown[];
  lanes?: unknown[];
  rounds?: unknown[];
  due?: boolean;
  runs?: WorkflowRun[];
}

/** The app's run list row for the round *id*. */
function run(laneName: string, id: string, name: string): WorkflowRun {
  return {
    run_id: `r-${id}`, workflow_id: WF, lane: laneName, folder: `f-${id}`, name, source_url: null,
    started_at: ago(180), last_event_at: ago(120), ended_at: ago(120),
    session_count: 1, step_count: 1, total_tokens: 1, estimated_cost_usd: null,
  };
}

/** One workflow's document. */
function doc({ group: held = group(), actions = buttons(), lanes = [], rounds = [], due = false }: Shape) {
  return {
    format: 1,
    workflows: [{
      id: WF, name: "checkout-flow", status: "idle", own: true, problem: null, lanes: 1, lanes_on: 1, runs: 1, open: 0,
      master_due: due, hide_off: false, group: held, actions,
    }],
    lanes, runs: [], rounds,
  };
}

/** Stand in for the app's reads and the two presses, then open the workflow's page. */
function show(shape: Shape = {}) {
  const made = {
    body: doc(shape),
    reads: 0,
    presses: [] as { to: string; body: unknown }[],
    onPress: (): Response => new Response(JSON.stringify(made.body)),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const to = new URL(String(input), "http://localhost").pathname.split(`/refinement/workflows/${WF}`)[1] ?? "";
    if ((init?.method ?? "GET") === "GET") {
      // The custom refinements and loop settings cards read their own endpoints; these tests ask nothing of them.
      if (to === "/refinements") {
        return new Response(JSON.stringify({ format: 1, refinements: [], refinement_texts: [], rounds: [], pull_requests: [], earlier: 0 }));
      }
      if (to === "/settings") {
        return new Response(JSON.stringify({ format: 1, settings: [], setting_texts: [], setting_defaults: [] }));
      }
      if (to === "/database") {
        return new Response(JSON.stringify({ is_set: false, connections: null }));
      }
      if (to === "/credentials") {
        return new Response(JSON.stringify({ clis: [], choices: [], picks: [] }));
      }
      made.reads += 1;
      return new Response(JSON.stringify(made.body));
    }
    made.presses.push({ to, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    return made.onPress();
  }));
  const folder = { folder_id: WF, owner_id: USER, name: "checkout-flow", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolders").mockResolvedValue([folder]);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...folder, groups: [], refinement: { repository: null } });
  const byLane = new Map<string, WorkflowRun[]>();
  for (const run of shape.runs ?? []) {
    const list = byLane.get(run.lane) ?? [];
    list.push(run);
    byLane.set(run.lane, list);
  }
  vi.spyOn(runsApi, "fetchWorkflowLanes").mockResolvedValue(
    [...byLane.entries()].map(([name, list]) => ({
      name,
      runs: list.length,
      newest: list[0]!,
      has_open_run: list.some((item) => item.ended_at === null),
    })),
  );
  const { Wrapper } = liveWrapper();
  render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  return made;
}

/** The card, once the records are on screen. */
const card = () => screen.findByRole("region", { name: "Master plan" });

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

it("lists each lane of the gathering group once, under its own state", async () => {
  show({
    group: group({
      done: [member("billing", "r1")], waiting: [member("search", "r2")], review: [member("emails", "r3")],
      failed: [member("imports", "r4")], missing: ["mobile"],
    }),
    lanes: ["billing", "search", "emails", "imports", "mobile"].map((name) => lane(name)),
  });
  const shown = await card();
  expect(shown).toHaveTextContent("Group 3, gathering");
  expect(within(shown).getAllByRole("term").map((term) => [term.textContent, term.nextElementSibling?.textContent])).toEqual([
    ["Plan done", "billing"],
    ["Planning", "search"],
    ["Waiting for you", "emails Open its plan"],
    ["Failed twice", "imports"],
    ["Not in yet", "mobile"],
  ]);
  expect(within(shown).getByRole("link", { name: "Open its plan" })).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/r3`);
});

it("says who is left for the next master: the lanes still planning, waiting or not in", async () => {
  show({
    group: group({
      done: [member("billing", "r1")], waiting: [member("search", "r2")], review: [member("emails", "r3")],
      failed: [member("imports", "r4")], missing: ["mobile"],
    }),
  });
  expect(await card()).toHaveTextContent("Left for the next master: search, emails, mobile.");
});

it("keeps Plan the master now off with the service's reason, and draws it from no status", async () => {
  show({ actions: buttons({ now: "No lane's plan is done yet" }), group: group({ missing: ["mobile"] }) });
  const shown = await card();
  expect(within(shown).getByRole("button", { name: "Plan the master now" })).toBeDisabled();
  expect(shown).toHaveTextContent("No lane's plan is done yet");
  expect(shown).toHaveTextContent("Nothing is in yet. It takes each lane's next run.");
});

it("sends the group number the page showed, and shows a refusal and reads again", async () => {
  const made = show({ group: group({ done: [member("billing", "r1")] }) });
  made.onPress = () => new Response(JSON.stringify({ detail: "this group's master has already started" }), { status: 409 });
  const now = within(await card()).getByRole("button", { name: "Plan the master now" });
  const read = made.reads;
  await userEvent.click(now);
  expect(await screen.findByRole("alert")).toHaveTextContent("This group's master has already started");
  expect(made.presses).toEqual([{ to: "/master", body: { n: 3 } }]);
  await waitFor(() => expect(made.reads).toBeGreaterThan(read));
});

it("says a master is starting, and offers Try again with the reason once it could not", async () => {
  const made = show({ group: group({ asked: true, done: [member("billing", "r1")] }), actions: buttons({ now: "A master is already asked for" }) });
  expect(await card()).toHaveTextContent("Starting a master plan…");
  made.body = doc({ group: group({ asked: true, done: [member("billing", "r1")], note: { code: "master_failed", summary: "The master could not start." } }) });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByRole("button", { name: "Try again" })).toBeEnabled();
  expect(await card()).toHaveTextContent("The master could not start.");
  expect(await card()).not.toHaveTextContent("Starting a master plan");
});

const PLANS: Shape = {
  group: group({ done: [member("billing", "b2")] }),
  lanes: [lane("billing"), lane("docs")],
  rounds: [
    round("b1", "billing", 90),
    round("b2", "billing", 50),
    round("d1", "docs", 80),
    round("d2", "docs", 30, { status: "plan_failed", grouped: false, stages: [stage("plan", 1, "failed", ago(25)), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")] }),
    master("m1", 2, [{ lane: "billing", run: "f-b1", round: "b1" }], {
      status: "pr_opened",
      stages: [stage("plan", 1, "done", ago(15)), stage("build", 2, "done", ago(10)), stage("pull_request", 3, "done", ago(5))],
    }),
  ],
  runs: [run("billing", "b2", "run-0412"), run("docs", "d1", "run-0399")],
};

it("offers each lane's newest finished plan and every master, and sends what is ticked", async () => {
  const made = show(PLANS);
  const shown = await card();
  const open = within(shown).getByRole("button", { name: "Plan the master again…" });
  await userEvent.click(open);
  expect(open).toHaveAttribute("aria-expanded", "true");
  const boxes = within(shown).getAllByRole("checkbox");
  expect(boxes.map((box) => box.closest("label")?.textContent)).toEqual([
    "billing run-0412 · plan done 45m ago",
    "docs run-0399 · plan done 1h ago",
    "Master of group 2 · plan done 15m ago · It already has a pull request",
  ]);
  expect(boxes[0]).toHaveFocus();
  const send = within(shown).getByRole("button", { name: "Plan the master again from the ticked plans" });
  expect(send).toBeDisabled();
  await userEvent.click(boxes[1]);
  await userEvent.click(boxes[2]);
  await userEvent.click(send);
  await waitFor(() => expect(made.presses).toEqual([{ to: "/replan", body: { n: 3, rounds: ["d1", "m1"] } }]));
});

it("says a lane's plan already has a pull request when it has one of its own", async () => {
  const built = [stage("plan", 1, "done", ago(75)), stage("build", 2, "done", ago(70)), stage("pull_request", 3, "done", ago(65))];
  show({
    lanes: [lane("billing"), lane("docs")],
    rounds: [round("b1", "billing", 50), round("d1", "docs", 80, { status: "pr_opened", grouped: false, stages: built })],
  });
  const shown = await card();
  await userEvent.click(within(shown).getByRole("button", { name: "Plan the master again…" }));
  expect(within(shown).getAllByRole("checkbox").map((box) => box.closest("label")?.textContent)).toEqual([
    "billing f-b1 · plan done 45m ago",
    "docs f-d1 · plan done 1h ago · It already has a pull request",
  ]);
});

it("keeps ticks on plans still listed after a notice and drops the others", async () => {
  const made = show(PLANS);
  await userEvent.click(within(await card()).getByRole("button", { name: "Plan the master again…" }));
  const boxes = within(await card()).getAllByRole("checkbox");
  await userEvent.click(boxes[0]);
  await userEvent.click(boxes[1]);
  // billing has a newer finished plan, so the one ticked leaves the list.
  made.body = doc({ ...PLANS, rounds: [...(PLANS.rounds as unknown[]), round("b3", "billing", 10)] });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(async () => expect(within(await card()).getAllByRole("checkbox")[0]).not.toBeChecked());
  await userEvent.click(within(await card()).getByRole("button", { name: "Plan the master again from the ticked plans" }));
  await waitFor(() => expect(made.presses).toEqual([{ to: "/replan", body: { n: 3, rounds: ["d1"] } }]));
});

it("drops the refusal of a pick list once the list is closed, by either button", async () => {
  const made = show(PLANS);
  made.onPress = () => new Response(JSON.stringify({ detail: "a master is starting already" }), { status: 409 });
  const toggle = within(await card()).getByRole("button", { name: "Plan the master again…" });
  for (const close of ["Cancel", "Plan the master again…"]) {
    await userEvent.click(toggle);
    const box = within(await card()).getAllByRole("checkbox")[0] as HTMLInputElement;
    if (!box.checked) await userEvent.click(box);
    await userEvent.click(within(await card()).getByRole("button", { name: "Plan the master again from the ticked plans" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("A master is starting already");
    await userEvent.click(within(await card()).getByRole("button", { name: close }));
    expect(screen.queryByRole("alert")).toBeNull();
  }
});

it("leaves a plan unticked when it comes back to the list", async () => {
  const made = show(PLANS);
  await userEvent.click(within(await card()).getByRole("button", { name: "Plan the master again…" }));
  await userEvent.click(within(await card()).getAllByRole("checkbox")[1]);
  // docs' plan is being written again, so for a while there is nothing of that lane to pick.
  const writing = { status: "planning", grouped: false, stages: [stage("plan", 1, "running"), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")] };
  made.body = doc({ ...PLANS, rounds: (PLANS.rounds as ReturnType<typeof round>[]).map((each) => (each.id === "d1" ? { ...each, ...writing } : each)) });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(async () => expect(within(await card()).getAllByRole("checkbox")).toHaveLength(2));
  made.body = doc(PLANS);
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(async () => expect(within(await card()).getAllByRole("checkbox")).toHaveLength(3));
  expect(within(await card()).getAllByRole("checkbox")[1]).not.toBeChecked();
  expect(within(await card()).getByRole("button", { name: "Plan the master again from the ticked plans" })).toBeDisabled();
});

it("shows someone who may not act the group and no button or box", async () => {
  show({ actions: [], group: group({ done: [member("billing", "r1")] }) });
  const shown = await card();
  expect(shown).toHaveTextContent("Plan done");
  expect(within(shown).queryByRole("button")).toBeNull();
  expect(within(shown).queryByRole("checkbox")).toBeNull();
});

it("draws no card for a workflow that never grouped a lane", async () => {
  show({ group: null, actions: [], lanes: [lane("billing", { grouping: "off" })] });
  expect(await screen.findByRole("listitem", { name: "billing lane" })).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Master plan" })).toBeNull();
});

it("names the plans it still holds from lanes that are now separate", async () => {
  show({
    group: group({ done: [member("billing", "r1"), member("docs", "r2")] }),
    lanes: [lane("billing", { grouping: "off" }), lane("docs", { grouping: "off" })],
  });
  const shown = await card();
  expect(shown).toHaveTextContent("Holds finished plans from billing, docs, from when they were grouped.");
  expect(shown).not.toHaveTextContent("No lane is grouped");
});

it("says no lane is grouped when nothing is held either", async () => {
  show({ lanes: [lane("billing", { grouping: "off" })] });
  expect(await card()).toHaveTextContent("No lane is grouped. Each lane that is on plans and builds on its own.");
});

it("says a failed master is not tried again, with no retry button", async () => {
  show({ rounds: [master("m1", 2, [], { status: "plan_failed", failure: { code: "plan_failed", summary: "Planning failed." }, stages: [stage("plan", 1, "failed", ago(5)), stage("build", 2, "waiting"), stage("pull_request", 3, "waiting")] })] });
  const shown = await card();
  expect(shown).toHaveTextContent("A master is not tried again on its own. Use Plan the master again.");
  expect(within(shown).queryByRole("button", { name: /retry/i })).toBeNull();
});

it("offers a master's build or pull request again, the latest or an earlier one, where its record does", async () => {
  const made = show({
    rounds: [
      master("m1", 1, [], { created_at: ago(600), status: "pr_failed", actions: [button("retry_pull_request", "Retry the pull request")] }),
      master("m2", 2, [], { status: "build_failed", actions: [button("retry_build", "Retry the build")] }),
    ],
  });
  const shown = await card();
  await userEvent.click(within(shown).getByRole("button", { name: "Retry the build" }));
  await userEvent.click(within(shown).getByRole("button", { name: "Retry the pull request" }));
  await waitFor(() => expect(made.presses.map((press) => press.to)).toEqual(["/rounds/m2/build/retry", "/rounds/m1/pull-request/retry"]));
});

it("says what each master drew from, and folds the earlier ones", async () => {
  show({
    rounds: [
      master("m1", 1, [{ lane: "billing", run: "f-b1", round: "b1" }], { created_at: ago(600), status: "pr_opened" }),
      master("m2", 2, [{ lane: "billing", run: "f-b2", round: "b2" }, { lane: null, run: null, round: "m1" }]),
      round("b1", "billing", 700),
      round("b2", "billing", 50),
    ],
    runs: [run("billing", "b2", "run-0412")],
  });
  const shown = await card();
  expect(shown).toHaveTextContent("Master of group 2");
  expect(shown).toHaveTextContent("Drawn from billing (run-0412) · An earlier master plan");
  expect(within(shown).getAllByRole("link", { name: "Open the master plan" }).map((link) => link.getAttribute("href"))).toEqual([
    `/tasks/workflows/${WF}/rounds/m2`,
    `/tasks/workflows/${WF}/rounds/m1`,
  ]);
  expect(within(shown).getByText("1 earlier master")).toBeInTheDocument();
});

it("resolves master source labels and offered plan names from run_name without loaded runs", async () => {
  const made = show({
    lanes: [lane("billing"), lane("docs")],
    rounds: [
      round("b1", "billing", 90, { run_name: "older-billing-run" }),
      round("d1", "docs", 80, { run_name: "older-docs-run" }),
      master("m1", 2, [{ lane: "billing", run: "f-b1", run_name: "older-billing-run", round: "b1" }, { lane: null, run: null, round: "m0" }]),
    ],
    runs: [],
  });
  const shown = await card();
  expect(shown).toHaveTextContent("Drawn from billing (older-billing-run) · An earlier master plan");
  await userEvent.click(within(shown).getByRole("button", { name: "Plan the master again…" }));
  const boxes = within(shown).getAllByRole("checkbox");
  expect(boxes.map((box) => box.closest("label")?.textContent)).toEqual([
    "billing older-billing-run · plan done 1h ago",
    "docs older-docs-run · plan done 1h ago",
    "Master of group 2 · plan done 15m ago",
  ]);
  await userEvent.click(boxes[0]);
  await userEvent.click(within(shown).getByRole("button", { name: "Plan the master again from the ticked plans" }));
  await waitFor(() => expect(made.presses).toEqual([{ to: "/replan", body: { n: 3, rounds: ["b1"] } }]));
});

it("says why the group before this one had no master", async () => {
  show({ group: group({ last: { number: 2, round: null, note: { code: "all_failed", summary: "Every lane's plan failed twice." } } }) });
  expect(await card()).toHaveTextContent("Group 2 had no master: Every lane's plan failed twice.");
});

it("names selected plans in order and lists missing lanes while a ticked master starts", async () => {
  show({
    group: group({ number: 2, asked: true, picked: ["b-beta", "b-alpha"], missing: ["alpha", "beta"] }),
    actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
    lanes: [lane("alpha"), lane("beta")],
    rounds: [round("b-alpha", "alpha", 80), round("b-beta", "beta", 60)],
  });
  const shown = await card();
  expect(within(shown).getAllByRole("term").map((term) => [term.textContent, term.nextElementSibling?.textContent])).toEqual([
    ["Not in yet", "alpha, beta"],
  ]);
  expect(within(shown).getByRole("status")).toHaveTextContent(
    "Starting a master plan from 2 selected plans: beta, alpha…",
  );
  expect(shown).not.toHaveTextContent("Nothing is in yet.");
  expect(within(shown).getByRole("button", { name: "Plan the master now" })).toBeDisabled();
  const paths = vi.mocked(fetch).mock.calls.map(([input]) => new URL(String(input), "http://localhost").pathname);
  expect(paths.filter((path) => path.endsWith(`/refinement/workflows/${WF}`))).toHaveLength(1);
  expect(paths.filter((path) => path.includes("/rounds/") || path.includes("/runs"))).toEqual([]);
});

it("uses singular phrasing for one selected plan and distinguishes repeated lanes and earlier masters", async () => {
  show({
    group: group({ number: 3, asked: true, picked: ["b-a1"], missing: ["alpha"] }),
    actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
    lanes: [lane("alpha")],
    rounds: [round("b-a1", "alpha", 80, { run_name: "run-one" })],
  });
  expect(within(await card()).getByRole("status")).toHaveTextContent(
    "Starting a master plan from the selected plan: alpha…",
  );
  cleanup();

  show({
    group: group({ number: 3, asked: true, picked: ["b-a2", "m1", "b-a1", "b-m-lane"], missing: ["alpha"] }),
    actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
    lanes: [lane("alpha"), lane("master")],
    rounds: [
      round("b-a1", "alpha", 120, { run_name: "run-one" }),
      round("b-a2", "alpha", 60, { run_name: "run-two" }),
      round("b-m-lane", "master", 50),
      master("m1", 1, []),
    ],
  });
  expect(within(await card()).getByRole("status")).toHaveTextContent(
    "Starting a master plan from 4 selected plans: alpha (run-two), Master of group 1, alpha (run-one), master…",
  );
});

it("disambiguates same-lane same-run plans by displayed minute and falls back to count when minutes collide", async () => {
  show({
    group: group({ number: 3, asked: true, picked: ["b-early", "b-late"], missing: ["alpha"] }),
    actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
    lanes: [lane("alpha")],
    rounds: [
      round("b-early", "alpha", 90, {
        run: "same-run",
        run_name: "Same Run",
        stages: [stage("plan", 1, "done", "2026-12-25T10:00:00Z"), stage("build", 2, "skipped"), stage("pull_request", 3, "skipped")],
      }),
      round("b-late", "alpha", 60, {
        run: "same-run",
        run_name: "Same Run",
        stages: [stage("plan", 1, "done", "2026-12-25T10:01:00Z"), stage("build", 2, "skipped"), stage("pull_request", 3, "skipped")],
      }),
    ],
  });
  const distinct = within(await card()).getByRole("status").textContent ?? "";
  expect(distinct).toContain("Starting a master plan from 2 selected plans: alpha (Same Run, ");
  expect(distinct).not.toContain("b-early");
  expect(distinct).not.toContain("b-late");
  const [firstPart, secondPart] = distinct.split(": ")[1]!.split("), ");
  expect(firstPart).not.toBe(secondPart?.replace(/\)\u2026$/, ""));
  cleanup();

  show({
    group: group({ number: 3, asked: true, picked: ["b-sec-1", "b-sec-2"], missing: ["alpha"] }),
    actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
    lanes: [lane("alpha")],
    rounds: [
      round("b-sec-1", "alpha", 90, {
        run: "same-run",
        run_name: "Same Run",
        stages: [stage("plan", 1, "done", "2026-12-25T10:00:10Z"), stage("build", 2, "skipped"), stage("pull_request", 3, "skipped")],
      }),
      round("b-sec-2", "alpha", 89, {
        run: "same-run",
        run_name: "Same Run",
        stages: [stage("plan", 1, "done", "2026-12-25T10:00:45Z"), stage("build", 2, "skipped"), stage("pull_request", 3, "skipped")],
      }),
    ],
  });
  const collided = within(await card()).getByRole("status");
  expect(collided).toHaveTextContent("Starting a master plan from 2 selected plans…");
  expect(collided.textContent).not.toContain("b-sec-1");
  expect(collided.textContent).not.toContain("b-sec-2");
});

it("retains count-only status without leaking IDs for missing or incomplete picked rounds", async () => {
  const cases = [
    {
      picked: ["missing-id"],
      rounds: [] as unknown[],
      expected: "Starting a master plan from the selected plan…",
    },
    {
      picked: ["b-alpha", "stale-id-42"],
      rounds: [round("b-alpha", "alpha", 80)],
      expected: "Starting a master plan from 2 selected plans…",
    },
    {
      picked: ["b-blank-lane"],
      rounds: [round("b-blank-lane", "", 80, { lane: null })],
      expected: "Starting a master plan from the selected plan…",
    },
    {
      picked: ["m-no-group"],
      rounds: [master("m-no-group", 1, [], { group: null })],
      expected: "Starting a master plan from the selected plan…",
    },
    {
      picked: ["c-custom"],
      rounds: [round("c-custom", "alpha", 80, { kind: "custom" })],
      expected: "Starting a master plan from the selected plan…",
    },
  ];
  for (const item of cases) {
    show({
      group: group({ number: 2, asked: true, picked: item.picked, missing: ["alpha"] }),
      actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
      lanes: [lane("alpha")],
      rounds: item.rounds,
    });
    const shown = await card();
    const status = within(shown).getByRole("status");
    expect(status).toHaveTextContent(item.expected);
    for (const id of item.picked) expect(shown.textContent).not.toContain(id);
    expect(within(shown).getAllByRole("term").map((term) => [term.textContent, term.nextElementSibling?.textContent])).toEqual([
      ["Not in yet", "alpha"],
    ]);
    cleanup();
  }
});

it("shows selected plans and missing lanes to shared viewers without buttons, and hides status on a group note", async () => {
  show({
    actions: [],
    group: group({ number: 2, asked: true, picked: ["b-alpha", "m1"], missing: ["alpha", "beta"] }),
    lanes: [lane("alpha"), lane("beta")],
    rounds: [round("b-alpha", "alpha", 80), master("m1", 1, [])],
  });
  const shared = await card();
  expect(within(shared).getByRole("status")).toHaveTextContent(
    "Starting a master plan from 2 selected plans: alpha, Master of group 1…",
  );
  expect(shared).not.toHaveTextContent("you ticked");
  expect(within(shared).getAllByRole("term").map((term) => [term.textContent, term.nextElementSibling?.textContent])).toEqual([
    ["Not in yet", "alpha, beta"],
  ]);
  expect(within(shared).queryByRole("button")).toBeNull();
  cleanup();

  show({
    group: group({
      number: 2,
      asked: true,
      picked: ["b-alpha"],
      missing: ["alpha", "beta"],
      note: { code: "master_failed", summary: "The master could not start." },
    }),
    lanes: [lane("alpha"), lane("beta")],
    rounds: [round("b-alpha", "alpha", 80)],
  });
  const noted = await card();
  expect(within(noted).queryByRole("status")).toBeNull();
  expect(noted).toHaveTextContent("The master could not start.");
  expect(within(noted).getByRole("button", { name: "Try again" })).toBeEnabled();
  expect(within(noted).getAllByRole("term").map((term) => [term.textContent, term.nextElementSibling?.textContent])).toEqual([
    ["Not in yet", "alpha, beta"],
  ]);
});

it("restores the unstarted empty message when a live refresh clears picked plans and keeps picker drafts separate", async () => {
  const made = show({
    group: group({ number: 2, asked: true, picked: ["b-alpha", "b-beta"], missing: ["alpha", "beta"] }),
    actions: buttons({ now: "A master is already asked for", again: "A master is already asked for" }),
    lanes: [lane("alpha"), lane("beta")],
    rounds: [round("b-alpha", "alpha", 80), round("b-beta", "beta", 60)],
  });
  expect(within(await card()).getByRole("status")).toHaveTextContent(
    "Starting a master plan from 2 selected plans: alpha, beta…",
  );
  expect(within(await card()).getAllByRole("term").map((term) => term.textContent)).toEqual(["Not in yet"]);

  made.body = doc({
    group: group({ number: 3, asked: false, picked: [], missing: ["alpha", "beta"] }),
    actions: buttons({ now: "No lane's plan is done yet" }),
    lanes: [lane("alpha"), lane("beta")],
    rounds: [round("b-alpha", "alpha", 80), round("b-beta", "beta", 60)],
  });
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(async () => expect(within(await card()).queryByRole("status")).toBeNull());
  expect(await card()).toHaveTextContent("Group 3, gathering. Nothing is in yet. It takes each lane's next run.");
  expect(within(await card()).queryByRole("term")).toBeNull();

  // Ticking a checkbox in the local chooser does not change the saved starting summary.
  await userEvent.click(within(await card()).getByRole("button", { name: "Plan the master again…" }));
  await userEvent.click(within(await card()).getAllByRole("checkbox")[0]);
  expect(within(await card()).queryByRole("status")).toBeNull();
  expect(await card()).toHaveTextContent("Group 3, gathering. Nothing is in yet. It takes each lane's next run.");
});

it("shows unconfirmed PR wording on a master while keeping recorded PR labels", async () => {
  show({
    rounds: [
      master("m1", 1, [], {
        created_at: ago(60),
        status: "pr_opened",
        stages: [stage("plan", 1, "done", ago(55)), stage("build", 2, "done", ago(50)), stage("pull_request", 3, "done", ago(45))],
      }),
      master("m2", 2, [], {
        created_at: ago(10),
        status: "pr_opening",
        stages: [stage("plan", 1, "done", ago(8)), stage("build", 2, "done", ago(5)), stage("pull_request", 3, "running")],
      }),
    ],
  });
  const shown = await card();
  expect(within(shown).getByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(within(shown).getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(shown).not.toHaveTextContent(/Opening the PR|Pull request running/);
  await userEvent.click(within(shown).getByText("1 earlier master"));
  expect(within(shown).getByText("PR opened")).toHaveClass("text-ok");
  await userEvent.click(within(shown).getByRole("button", { name: "Plan the master again…" }));
  expect(shown).toHaveTextContent("It already has a pull request");
});
