import { readFileSync } from "node:fs";

import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";

import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import {
  cancelAction, EVAL, evalDocument, gateRecord, mapDocument, note, seatRecord, stage, stages, TASK, taskRecord, trialRecord,
} from "../eval-records.test-support";
import { EvalPageView } from "./eval-page";

const USER = identityStore.PRESETS.contributor.userId;
const PARENT = "eval-0123456789abcdef";
const WORKFLOW = "f0000000-0000-4000-8000-000000000001";
const NOTICE = `refinement_evals:${USER}`;
const NO_ANSWER = "No answer came back, so this may already be under way.";

type Answer = { status?: number; body: unknown };

/** Stand in for the app's eval read and cancel route. */
function app(first: Answer = { body: evalDocument() }, evalId = EVAL) {
  const made = {
    read: first,
    reads: 0,
    variation: { status: 503, body: {} } as Answer,
    presses: 0,
    reasons: { drafts: [], rounds: [] } as unknown,
    map: { format: 1, map: null } as unknown,
    buildForm: { status: 404, body: { detail: "Eval not found" } } as Answer,
    buildFormReads: 0,
    /** What a cancel answers; by default it is accepted and the next read says so. */
    onCancel: (): Answer | Promise<Answer> => {
      made.read = { body: evalDocument({ cancel_requested_at: "2026-12-23T10:05:00Z" }) };
      return made.read;
    },
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input), "http://localhost");
    const base = `/refinement/evals/${evalId}`;
    let answer: Answer;
    if (pathname.endsWith(base) && (init?.method ?? "GET") === "GET") {
      made.reads += 1;
      answer = made.read;
    } else if (pathname.endsWith(`/refinement/eval-library/${PARENT}/variation`)) {
      answer = made.variation;
    } else if (pathname.endsWith(`${base}/reasons`)) {
      answer = { body: made.reasons };
    } else if (pathname.endsWith(`${base}/retry-form`)) {
      answer = { status: 404, body: { detail: "Eval not found" } };
    } else if (pathname.endsWith(`${base}/map`)) {
      answer = { body: await made.map };
    } else if (pathname.endsWith(`${base}/resume-form`)) {
      answer = { status: 404, body: { detail: "Eval not found" } };
    } else if (pathname.endsWith(`${base}/build-form`)) {
      made.buildFormReads += 1;
      answer = made.buildForm;
    } else if (pathname.endsWith(`${base}/cancel`) && init?.method === "POST") {
      made.presses += 1;
      answer = await made.onCancel();
    } else {
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
    }
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return made;
}

/** Mount the page inside the tab's live stream. */
function renderEval(evalId = EVAL) {
  const { Wrapper } = liveWrapper();
  return render(<EvalPageView evalId={evalId} />, { wrapper: Wrapper });
}

/** The page once its eval is read. */
async function open(first?: Answer) {
  const made = app(first);
  const page = renderEval();
  await screen.findByRole("heading", { name: "Ticket triage" });
  return { made, page };
}

/** Hold the map response until the page shows its loading state. */
function mapPage(record: Record<string, unknown>) {
  const made = app({ body: evalDocument(record) });
  const reply = Promise.withResolvers<unknown>();
  made.map = reply.promise;
  const page = renderEval();

  /** A missing map must settle just as a saved one does, without an error. */
  async function settleMap(map: unknown) {
    await screen.findByText("Loading map…");
    reply.resolve({ format: 1, map });
    await waitFor(() => expect(screen.queryByText("Loading map…")).not.toBeInTheDocument());
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    const region = screen.queryByRole("region", { name: "Workflow map" });
    if (map === null) expect(region).not.toBeInTheDocument();
    else expect(region).toBeInTheDocument();
  }

  return { made, page, settleMap };
}

/** The text of each stage, in the order drawn. */
function stageLine() {
  return within(screen.getByRole("list", { name: "Stages" })).getAllByRole("listitem").map((item) => item.textContent);
}

/** The part of the page that shows the task *name*. */
function task(name = TASK) {
  return screen.getByRole("region", { name });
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

it("gives each task section the UUID anchor the Eval library links to", async () => {
  const record = taskRecord();
  await open({ body: evalDocument({}, [record]) });
  expect(task()).toHaveAttribute("id", `task-${record.id}`);
  expect(task()).toHaveClass("scroll-mt-24");
});

it("scrolls to the task named in the URL once the async eval shows its tasks", async () => {
  const scrolled: Element[] = [];
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    value: function mockScroll(this: Element) {
      scrolled.push(this);
    },
  });
  onTestFinished(() => {
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    window.history.replaceState(null, "", "/");
  });
  const record = taskRecord();
  window.history.replaceState(null, "", `/#task-${record.id}`);
  await open({ body: evalDocument({}, [record]) });
  expect(scrolled).toContain(task());
});

it("scrolls when a live refresh adds the task named in the URL", async () => {
  const scrolled: Element[] = [];
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    value: function mockScroll(this: Element) {
      scrolled.push(this);
    },
  });
  onTestFinished(() => {
    Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    window.history.replaceState(null, "", "/");
  });
  const record = taskRecord();
  window.history.replaceState(null, "", `/#task-${record.id}`);
  const { made } = await open({ body: evalDocument({}, []) });
  expect(scrolled).toEqual([]);
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  made.read = { body: evalDocument({}, [record]) };
  act(() => emitChange([NOTICE]));
  const section = await screen.findByRole("region", { name: TASK });
  expect(section).toHaveAttribute("id", `task-${record.id}`);
  await waitFor(() => expect(scrolled).toContain(section));
});

it("reads a held team eval as held for the reader, never as done or passed", async () => {
  await open({
    body: evalDocument(
      { status: "held", actions: [] },
      [taskRecord({ status: "held" })],
      [gateRecord(1, "held", "A person has to judge this round.")],
    ),
  });
  // The head of the page, the task and its round.
  expect(screen.getAllByText("Held for you")).toHaveLength(3);
  expect(screen.getByText("A team eval never passes by itself: it waits for your decision.")).toBeInTheDocument();
  expect(within(task()).getByText("A person has to judge this round.")).toBeInTheDocument();
  expect(screen.queryByText("Passed")).not.toBeInTheDocument();
  expect(screen.queryByText("Done")).not.toBeInTheDocument();
});

it("does not say a team waits where the held eval is no team's", async () => {
  await open({ body: evalDocument({ status: "held", type: "single", actions: [] }) });
  expect(screen.getByText("Held for you")).toBeInTheDocument();
  expect(screen.queryByText(/A team eval/)).not.toBeInTheDocument();
});

it("reads a map-only eval as mapped even with a missing map", async () => {
  const { settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  await settleMap(null);
  expect(screen.getByText("Mapped")).toBeInTheDocument();
  expect(screen.getByText("Workflow mapped. No tasks.")).toBeInTheDocument();
});

it("shows a mapped eval's map, what needs work open, and an agent's words as plain text", async () => {
  const said = "<img src=x onerror=alert(1)> [docs](http://example.com/x)";
  const { made, page, settleMap } = mapPage({ status: "running", map_only: true, stages: stages() });
  await screen.findByRole("heading", { name: "Ticket triage" });
  expect(screen.queryByText("Loading map…")).not.toBeInTheDocument();
  expect(screen.queryByText("No task written yet.")).not.toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  made.read = { body: evalDocument({ status: "done", map_only: true, actions: [] }) };
  act(() => emitChange([NOTICE]));
  await settleMap(mapDocument([
    { section: "processes", subject: "export-worker", detail: said, basis: "observed", support: "adapter_required", found_in: ["event:s1/42"] },
    { section: "lifecycle", subject: "Lead plans", detail: "The lead writes a plan.", basis: "configured", support: "harness", found_in: [] },
    // Codes the page has no words for, spelled like members every plain object has.
    { section: "constructor", subject: "Nightly job", detail: "A job runs at night.", basis: "observed", support: "toString", found_in: [] },
  ]).map);
  const needs = screen.getByText("Needs work (2)").closest("details") as HTMLElement;
  expect(needs).toHaveAttribute("open");
  expect(within(needs).getByText("Needs adapter")).toBeInTheDocument();
  expect(within(needs).getByText(said)).toBeInTheDocument();
  expect(screen.getByText("Workflow steps (1)").closest("details")).not.toHaveAttribute("open");
  expect(within(needs).getByText("toString")).toBeInTheDocument();
  expect(screen.getByText("constructor (1)")).toBeInTheDocument();
  expect(page.container.querySelector("img")).toBeNull();
  expect(screen.queryByRole("link", { name: /docs/ })).not.toBeInTheDocument();
});

it("shows the saved setup needs and trial outlook of a mapped eval", async () => {
  const { settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  await settleMap({
    ...mapDocument([]).map,
    outlook: {
      mapped: true,
      needs: [{ name: "Export worker", support: "adapter_required" }, { name: "Git history", support: "git_history" }],
      trial: { runs: false, minutes: 12, why_not: "git_history" },
    },
  });
  expect(screen.getByText("Export worker")).toBeInTheDocument();
  expect(screen.getByText("Git history")).toBeInTheDocument();
  expect(screen.getByText("Needs Git history")).toBeInTheDocument();
  expect(screen.getByText(/12 minutes/)).toBeInTheDocument();
  expect(screen.getByText(/missing Git history/)).toBeInTheDocument();
  expect(screen.getByText(/Live trial: will not run/)).toHaveClass("text-warn");
});

it("shows a saved map after a build fails", async () => {
  const { settleMap } = mapPage({ status: "failed", map_only: false, actions: [] });
  await settleMap({ ...mapDocument([]).map, outlook: {
    mapped: true, needs: [], trial: { runs: false, minutes: 10, why_not: "retry" },
  } });
  expect(screen.getByText(/A retry keeps the live trial off/)).toBeInTheDocument();
});

it("reveals a saved map when a running build fails", async () => {
  const { made, settleMap } = mapPage({ status: "running", map_only: false });
  await screen.findByRole("heading", { name: "Ticket triage" });
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  expect(screen.queryByText("Loading map…")).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Workflow map" })).not.toBeInTheDocument();
  made.read = { body: evalDocument({ status: "failed", map_only: false, actions: [] }) };
  act(() => emitChange([NOTICE]));
  await settleMap(mapDocument([]).map);
});

it.each([
  ["box_off", "The live trial is switched off."],
  ["unknown_runtime", "The runtime availability was not recorded."],
  ["future_reason", "future_reason"],
])("shows the trial reason %s", async (reason, text) => {
  const { settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  await settleMap({ ...mapDocument([]).map, outlook: {
    mapped: true, needs: [], trial: { runs: false, minutes: 10, why_not: reason },
  } });
  expect(screen.getByText((_, node) => node?.tagName === "P" &&
    !!node.textContent?.startsWith("Live trial:") && node.textContent.includes(text))).toBeInTheDocument();
  if (reason === "unknown_runtime") expect(screen.getByText(/Live trial: unknown/)).toHaveClass("text-warn");
});

it("shows when a mapped trial will run", async () => {
  const { settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  await settleMap({ ...mapDocument([]).map, outlook: {
    mapped: true, needs: [], trial: { runs: true, minutes: 1, why_not: null },
  } });
  expect(screen.getByText("Live trial: will run if the build passes its checks · 1 minute.")).toHaveClass("text-ok");
});

it("keeps an old map without outlook readable", async () => {
  const { settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  await settleMap(mapDocument([]).map);
  expect(screen.queryByText("Setup outlook")).not.toBeInTheDocument();
});

it("keeps a failed build readable with a missing map", async () => {
  const { settleMap } = mapPage({ status: "failed", map_only: false, actions: [], failure: note("Build failed.") });
  await settleMap(null);
  expect(screen.getByText("Build failed.")).toBeInTheDocument();
});

it.each(["queued", "running"])("says Starting for a %s eval until its first stage starts", async (status) => {
  await open({ body: evalDocument({ status, stages: stages() }) });
  expect(screen.getByText("Starting")).toBeInTheDocument();
  expect(screen.getByText("No task written yet.")).toBeInTheDocument();
});

it("shows a change as it is told of it, without a reload", async () => {
  const { made } = await open({ body: evalDocument({ stages: stages() }) });
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  made.read = { body: evalDocument({ stages: stages({ evidence: "done", map: "running" }) }) };
  act(() => emitChange([NOTICE]));
  await waitFor(() => expect(screen.getByText("Running")).toBeInTheDocument());
  expect(stageLine().slice(0, 2)).toEqual(["Evidence done", "Map running"]);
});

it("draws the record's stages in its order, an unknown one and an unknown state in plain words", async () => {
  const listed = [stage("gates", "done"), stage("team_review", "sent_back"), stage("plan")];
  await open({ body: evalDocument({ stages: listed }) });
  expect(stageLine()).toEqual(["Gates done", "team review sent back", "Plan waiting"]);
});

it.each([
  ["eval", evalDocument({ status: "waiting_for_parts" }), "waiting for parts"],
  ["task", evalDocument({}, [taskRecord({ status: "sent_back" })]), "sent back"],
  ["round", evalDocument({}, [taskRecord()], [gateRecord(1, "set_aside")]), "set aside"],
])("draws an unknown %s status in plain words", async (_what, body, words) => {
  await open({ body });
  expect(screen.getByText(words)).toBeInTheDocument();
});

it("lists each task tried and not kept, an unknown status in plain words", async () => {
  await open({
    body: evalDocument({
      status: "failed", actions: [], failure: note("No task was kept."),
      attempts: [
        { task: "merge_tickets", status: "set_aside", reason: note("It could not be checked.") },
        { task: null, status: "skipped", reason: null },
      ],
    }),
  });
  const kept = within(screen.getByRole("list", { name: "Tasks not kept" })).getAllByRole("listitem");
  expect(kept.map((item) => item.textContent)).toEqual([
    "merge_tickets set aside It could not be checked.",
    "A task skipped",
  ]);
  expect(screen.getByText("No task was kept.")).toBeInTheDocument();
});

it("leaves a try that was kept out of the ones not kept", async () => {
  await open({
    body: evalDocument({
      status: "passed", actions: [],
      attempts: [
        { task: "merge_tickets", status: "retained", reason: null },
        { task: "close_stale", status: "failed", reason: note("It could not be checked.") },
      ],
    }),
  });
  const rows = within(screen.getByRole("list", { name: "Tasks not kept" })).getAllByRole("listitem");
  expect(rows.map((item) => item.textContent)).toEqual(["close_stale failed It could not be checked."]);
});

it("shows markup in a record's text as the text it is", async () => {
  const markup = '<a href="https://example.com">open</a> **now** [here](https://example.com)';
  await open({
    body: evalDocument({ status: "failed", actions: [], failure: note(markup) }, [taskRecord({ reason: note(markup) })]),
  });
  expect(screen.getAllByText(markup)).toHaveLength(2);
  expect(screen.queryByRole("link", { name: /open|here/ })).not.toBeInTheDocument();
});

it("shows the round being run under its task, after the ones that ended", async () => {
  const running = stages({ evidence: "done", map: "done", plan: "done", create: "done" });
  running[4] = stage("gates", "running", { task: TASK, round: 2, of: 3 });
  await open({ body: evalDocument({ stages: running }, [taskRecord()], [gateRecord(1, "rejected", "A check failed.")]) });
  const rounds = within(task()).getAllByRole("listitem").map((item) => item.textContent);
  expect(rounds).toEqual(["Round 1 of 3 Rejected A check failed. made_up", "Round 2 of 3 running"]);
});

it("shows a round's verdict once, when the stage still says it runs", async () => {
  const running = [stage("gates", "running", { task: TASK, round: 1, of: 3 })];
  await open({ body: evalDocument({ stages: running }, [taskRecord()], [gateRecord(1, "accepted")]) });
  const rounds = within(task()).getAllByRole("listitem").map((item) => item.textContent);
  expect(rounds).toEqual(["Round 1 of 3 Accepted"]);
});

it("gives each round its own reasons, also where two have no number", async () => {
  const round = (at: number) => gateRecord(at, "held", null, { number: null });
  const made = app({ body: evalDocument({}, [taskRecord()], [round(1), round(2)]) });
  const said = (line: string) => ({ task: TASK, task_id: taskRecord().id, number: null, problems: [line], criteria: [] });
  made.reasons = { drafts: [], rounds: [said("The first stopped."), said("The second stopped.")] };
  renderEval();
  expect(await screen.findByText("The second stopped.")).toBeTruthy();
  expect(screen.getAllByText("The first stopped.")).toHaveLength(1);
});

it("counts what a draft stopped for setup lacks", async () => {
  await open({ body: evalDocument({}, [taskRecord({ status: "setup_draft", setup: { missing: 3, next: 1 } })]) });
  expect(within(task()).getByText("Needs setup: 3 things missing")).toBeInTheDocument();
});

it("links an eval to the earlier one whose map or task it uses", async () => {
  await open({ body: evalDocument({ from_map: "eval-made-up-0", retry_of: "eval-made-up-2" }) });
  expect(screen.getByRole("link", { name: "From an earlier map" })).toHaveAttribute("href", "/tasks/evals/eval-made-up-0");
  expect(screen.getByRole("link", { name: "Retry of an earlier eval" })).toHaveAttribute("href", "/tasks/evals/eval-made-up-2");
});

it("asks again before cancelling, sends one press and then reads Cancelling", async () => {
  const user = userEvent.setup();
  const { made } = await open();
  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  expect(screen.getByText("This stops the job.")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Keep running" }));
  expect(made.presses).toBe(0);

  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  expect(await screen.findByText("Cancelling")).toBeInTheDocument();
  expect(screen.getByText("Stopping the job and its containers.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /Cancel|Sending/ })).not.toBeInTheDocument();
  expect(made.presses).toBe(1);
});

it("draws the confirm's two buttons with styles the stylesheet has", async () => {
  await open();
  await userEvent.click(screen.getByRole("button", { name: "Cancel eval" }));
  // Relative to web/, where vitest.config.mts runs every suite.
  const styles = readFileSync("src/app/globals.css", "utf8");
  for (const name of ["Keep running", "Cancel eval"]) {
    const kinds = [...screen.getByRole("button", { name }).classList].filter((each) => each.startsWith("button-"));
    expect(kinds).not.toEqual([]);
    for (const kind of kinds) expect(styles).toMatch(new RegExp(`\\.${kind}(?![\\w-])`));
  }
});

it("offers nothing to press while a press is out", async () => {
  const user = userEvent.setup();
  const made = app();
  let answer: (value: Answer) => void = () => {};
  made.onCancel = () => new Promise<Answer>((resolve) => { answer = resolve; });
  renderEval();
  await user.click(await screen.findByRole("button", { name: "Cancel eval" }));
  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  expect(screen.getByRole("button", { name: "Sending…" })).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Cancel eval" })).not.toBeInTheDocument();
  await act(async () => answer({ body: evalDocument() }));
});

it("still reads Cancelling after a reload, with nothing to press", async () => {
  await open({ body: evalDocument({ cancel_requested_at: "2026-12-23T10:05:00Z" }) });
  expect(screen.getByText("Cancelling")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Cancel eval" })).not.toBeInTheDocument();
});

it("offers Cancel only where the record does", async () => {
  await open({ body: evalDocument({ actions: [] }) });
  expect(screen.queryByRole("button", { name: "Cancel eval" })).not.toBeInTheDocument();
});

it("keeps a Cancel the record turns off from being pressed, and says why", async () => {
  await open({ body: evalDocument({ actions: [cancelAction({ enabled: false, why_not: "The job is ending." })] }) });
  expect(screen.getByRole("button", { name: "Cancel eval" })).toBeDisabled();
  expect(screen.getByText("The job is ending.")).toBeInTheDocument();
});

it("stops an open confirm from being pressed once the record turns Cancel off", async () => {
  const user = userEvent.setup();
  const { made } = await open();
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  made.read = { body: evalDocument({ actions: [cancelAction({ enabled: false, why_not: "The job is ending." })] }) };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("The job is ending.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Cancel eval" })).toBeDisabled();
});

it.each<[string, Answer, string]>([
  ["a refusal in the service's words", { status: 409, body: { detail: "this eval has ended" } }, "This eval has ended"],
  ["no answer as perhaps under way", { status: 503, body: { detail: "Refinement is unavailable. Try again later." } }, NO_ANSWER],
  ["that the eval is not found", { status: 404, body: { detail: "Eval not found" } }, "This eval was not found."],
])("shows %s, and reads the eval again", async (_what, refused, said) => {
  const user = userEvent.setup();
  const { made } = await open();
  made.onCancel = () => {
    made.read = { body: evalDocument({ status: "cancelled", actions: [] }) };
    return refused;
  };
  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  await user.click(screen.getByRole("button", { name: "Cancel eval" }));
  expect((await screen.findByRole("alert")).textContent).toBe(said);
  expect(await screen.findByText("Cancelled")).toBeInTheDocument();
});

it("says an eval that is not there, or not the reader's, is not found", async () => {
  app({ status: 404, body: { detail: "Eval not found" } });
  renderEval();
  expect(await screen.findByRole("alert")).toHaveTextContent("Eval not found.");
  expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
});

it("says an outage is one, and reads again on Retry", async () => {
  const user = userEvent.setup();
  const made = app({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  renderEval();
  expect(await screen.findByText("Refinement is unavailable. Try again later.")).toBeInTheDocument();
  made.read = { body: evalDocument() };
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { name: "Ticket triage" })).toBeInTheDocument();
});

it("keeps what it showed when a later read fails, and says so", async () => {
  const { made } = await open();
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  made.read = { status: 503, body: { detail: "Refinement is unavailable. Try again later." } };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Could not refresh this eval.", {}, { timeout: 5000 })).toBeInTheDocument();
  expect(screen.getByRole("list", { name: "Stages" })).toBeInTheDocument();
});

/** A round's checks: nothing linted or reviewed, but for *over*. */
function checks(over: Record<string, unknown> = {}) {
  return { lint: { status: "not_run", count: 0, rules: [] }, check: [], analyze: [], report: [], ...over };
}

/** The cells of the scores table, a row at a time. */
function scoreRows() {
  const rows = within(screen.getByRole("table", { name: "Scores" })).getAllByRole("row");
  return rows.map((row) => Array.from(row.querySelectorAll("th, td"), (cell) => cell.textContent));
}

it("opens a held round with its results, and never reads it as accepted", async () => {
  const held = gateRecord(1, "held", "The team's trial run did not finish cleanly.", {
    checks: checks({
      lint: { status: "clean", count: 0, rules: [] },
      check: [{ id: "scope", outcome: "pass" }, { id: "typos", outcome: "fail" }],
    }),
    trials: [
      trialRecord("team", { done: 0.5 }, {
        seats: [seatRecord("planner", 0), seatRecord("coder", "not_started", false)], seconds: 720, cost: 1.2,
      }),
    ],
  });
  await open({ body: evalDocument({ status: "held" }, [taskRecord({ status: "held" })], [held]) });
  const block = task();
  expect(within(block).getAllByText("Held for you")).toHaveLength(2);
  expect(within(block).queryByText("Accepted")).not.toBeInTheDocument();
  expect(within(block).getByText("made_up")).toBeInTheDocument();
  expect(within(block).getByText("Clean")).toBeInTheDocument();
  expect(within(block).getByText("1 pass, 1 fail: typos")).toBeInTheDocument();
  expect(within(block).getByText("12:00 · cost $1.20 · 1 of 2 agents ran")).toBeInTheDocument();
  expect(within(block).getByText("planner (claude · model-a): ran, saved its run")).toBeInTheDocument();
  expect(within(block).getByText("coder (claude · model-a): did not start")).toBeInTheDocument();
});

it("says a team run that stopped with no score did so, and never shows a zero for it", async () => {
  const held = gateRecord(1, "held", "The team's trial run did not finish cleanly.", {
    trials: [trialRecord("team", {}, { status: "exception" })],
  });
  await open({ body: evalDocument({ status: "held" }, [taskRecord({ status: "held" })], [held]) });
  expect(scoreRows()).toEqual([
    ["Score", "NOP", "Oracle", "Team"],
    ["Result", "Not run", "Not run", "Stopped with an error"],
  ]);
  expect(screen.getByText("Stopped with an error · no score")).toBeInTheDocument();
  expect(screen.queryByText("0.00")).not.toBeInTheDocument();
});

it("lines each score up by its dimension's name, and says how a run with scores ended", async () => {
  const held = gateRecord(1, "held", "A person has to judge this round.", {
    trials: [
      trialRecord("nop", { done: 0, quality: 0 }),
      trialRecord("oracle", { quality: 0.5, done: 1 }),
      trialRecord("team", { reward: 0.25, done: 0.5 }, { status: "timed_out" }),
    ],
  });
  await open({ body: evalDocument({ status: "held" }, [taskRecord({ status: "held" })], [held]) });
  expect(scoreRows()).toEqual([
    ["Score", "NOP", "Oracle", "Team"],
    ["reward", "—", "—", "0.25"],
    ["done", "0.00", "1.00", "0.50"],
    ["quality", "0.00", "0.50", "—"],
    ["Result", "Scored", "Scored", "Timed out"],
  ]);
});

it("opens another round on a press, with fields and words it does not know", async () => {
  const newer = gateRecord(1, "rejected", "A check failed.", {
    newer_step: [],
    checks: checks({ newer_check: [], lint: { status: "findings", count: 2, rules: ["long_file"] } }),
    trials: [{ ...trialRecord("nop", {}, { status: "half_done" }), newer: true }],
  });
  await open({ body: evalDocument({ type: "single" }, [taskRecord()], [newer]) });
  const line = within(task()).getByRole("button", { name: "Round 1" });
  expect(line).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
  await userEvent.click(line);
  expect(screen.getByText("2 findings: long_file")).toBeInTheDocument();
  expect(scoreRows()).toEqual([["Score", "NOP", "Oracle"], ["Result", "half done", "Not run"]]);
});

it("says how a team run ended when nothing else of it was recorded", async () => {
  const held = gateRecord(1, "held", "A person has to judge this round.", { trials: [trialRecord("team", { done: 1 })] });
  await open({ body: evalDocument({ status: "held" }, [taskRecord({ status: "held" })], [held]) });
  expect(screen.getByText("Team run").nextElementSibling).toHaveTextContent("Scored");
});

it("counts lint findings that come with no rule name, with no colon left over", async () => {
  const held = gateRecord(1, "held", "A person has to judge this round.", {
    checks: checks({ lint: { status: "findings", count: 1, rules: [] } }),
  });
  await open({ body: evalDocument({ status: "held" }, [taskRecord({ status: "held" })], [held]) });
  expect(screen.getByText("Lint").nextElementSibling).toHaveTextContent(/^1 finding$/);
});

it("shows builder CLI, source round reference as plain text, and links a task to its earlier attempt", async () => {
  const prevTask = "3f1c2a9e-0000-5000-8000-000000000000";
  await open({
    body: evalDocument(
      { builder: { cli: "codex", model: "gpt-5", effort: "high" }, round: "run-round-7", retry_of: "eval-made-up-2" },
      [taskRecord({ previous: prevTask })],
    ),
  });
  expect(screen.getByText(/team · codex · gpt-5 · high · started/)).toBeInTheDocument();
  expect(screen.getByText("Round run-round-7")).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: /run-round-7/ })).not.toBeInTheDocument();
  expect(task()).toHaveAttribute("id", `task-${taskRecord().id}`);
  expect(within(task()).getByRole("link", { name: "Earlier attempt" })).toHaveAttribute(
    "href",
    `/tasks/evals/eval-made-up-2#task-${prevTask}`,
  );
});

it("omits the earlier attempt link when retry_of is null", async () => {
  await open({
    body: evalDocument({ retry_of: null }, [taskRecord({ previous: "3f1c2a9e-0000-5000-8000-000000000000" })]),
  });
  expect(within(task()).queryByRole("link", { name: "Earlier attempt" })).not.toBeInTheDocument();
});

it("scrolls to a task hash fragment after an uncached eval finishes loading", async () => {
  const anchor = `task-${taskRecord().id}`;
  window.location.hash = `#${encodeURIComponent(anchor)}`;
  const scrolled: string[] = [];
  const original = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = function () {
    scrolled.push(this.id);
  };
  try {
    const delayed = Promise.withResolvers<Response>();
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const { pathname } = new URL(String(input), "http://localhost");
      if (pathname.endsWith(`/refinement/evals/${EVAL}`)) return delayed.promise;
      if (pathname.endsWith("/reasons")) return new Response(JSON.stringify({ drafts: [], rounds: [] }));
      throw new Error(`unexpected fetch ${pathname}`);
    }));
    renderEval();
    expect(screen.getByText("Loading eval…")).toBeInTheDocument();
    expect(scrolled).toEqual([]);
    await act(async () => delayed.resolve(new Response(JSON.stringify(evalDocument({}, [taskRecord()])))));
    await screen.findByRole("region", { name: TASK });
    await waitFor(() => expect(scrolled).toEqual([anchor]));
  } finally {
    HTMLElement.prototype.scrollIntoView = original;
    window.location.hash = "";
  }
});

it("renders step scores, team model, and criteria when present and omits them on legacy records", async () => {
  const multi = gateRecord(1, "held", "A person has to judge this round.", {
    trials: [
      trialRecord("nop", { reward: 0 }, {
        steps: [[{ dimension: "reward", value: 0 }], [{ dimension: "reward", value: 0 }]],
      }),
      trialRecord("oracle", { reward: 0.75 }, {
        steps: [[{ dimension: "reward", value: 0.5 }], [{ dimension: "reward", value: 1 }]],
      }),
      trialRecord("team", { reward: 0.5 }, {
        model: "team-model",
        seats: [{ seat: "lead", exit: 0, trajectory: true }],
        criteria: [
          { dimension: "reward", name: "triaged", value: 0.5, weight: 1 },
          { dimension: "quality", name: "clear", value: null, weight: null },
        ],
      }),
    ],
  });
  await open({ body: evalDocument({ status: "held" }, [taskRecord({ status: "held" })], [multi]) });
  const stepRows = within(screen.getByRole("table", { name: "Step scores" })).getAllByRole("row")
    .map((row) => Array.from(row.querySelectorAll("th, td"), (cell) => cell.textContent));
  expect(stepRows).toEqual([
    ["Step score", "NOP 1", "Oracle 1", "NOP 2", "Oracle 2"],
    ["reward", "0.00", "0.50", "0.00", "1.00"],
  ]);
  expect(screen.getByText(/team-model/)).toBeInTheDocument();
  expect(screen.getByText("lead: ran, saved its run")).toBeInTheDocument();
  expect(screen.getByText("reward · triaged: 0.50 (weight 1)")).toBeInTheDocument();
  expect(screen.getByText("quality · clear")).toBeInTheDocument();
});

it("keeps round details clean when optional trial fields are omitted", async () => {
  const legacy = gateRecord(1, "held", "A person has to judge this round.", {
    trials: [{
      agent: "team",
      status: "scored",
      scores: [{ dimension: "reward", value: 1 }],
      seats: [{ seat: "lead", exit: 0, trajectory: true }],
      seconds: 30,
      cost: null,
    }],
  });
  await open({ body: evalDocument({ status: "held", round: undefined }, [taskRecord({ status: "held", previous: undefined })], [legacy]) });
  expect(screen.queryByRole("table", { name: "Step scores" })).not.toBeInTheDocument();
  expect(screen.queryByText("Criteria")).not.toBeInTheDocument();
  expect(screen.getByText("lead: ran, saved its run")).toBeInTheDocument();
});

it.each([true, false])("links to the variation form with a saved task present: %s", async (hasTask) => {
  const record = taskRecord({ eval: PARENT });
  const ancestor = hasTask ? "eval-00000000000000a1" : record.id;
  const body = evalDocument({ id: PARENT, round: "round-1", variation_of: ancestor }, hasTask ? [record] : []);
  const made = app({ body }, PARENT);
  made.variation = { body: { format: 1, seed: {
    variation_of: PARENT, eval: PARENT, workflow: WORKFLOW, round: "round-1", folder: null, commit: null, use_refinement_rubric: false,
  } } };
  renderEval(PARENT);
  const link = await screen.findByRole("link", { name: "Make variation" });
  expect(link).toHaveAttribute("href", `/tasks/workflows/${WORKFLOW}/rounds/round-1/eval?variation=${hasTask ? record.id : PARENT}`);
  expect(screen.getByRole("link", { name: hasTask ? "Variation of an eval" : "Variation of a task" })).toHaveAttribute(
    "href", hasTask ? `/tasks/evals/${ancestor}` : `/tasks/eval-library/${ancestor}`,
  );
});

const WF_ID = "f0000000-0000-4000-8000-000000000001";
const ROUND_ID = "shop-web-1";

/** A minimal valid build-form response for the map action tests. */
function buildFormDoc(over: Record<string, unknown> = {}) {
  return {
    format: 1,
    workflow: WF_ID,
    build_form: {
      parent: EVAL,
      round: ROUND_ID,
      mapped: {
        repository: "example-org/notes",
        folder: "plugins/shop",
        commit: "a1b2c3d",
        must_do: "Check order",
        scenarios: "",
        success_criteria: "",
        network: "open",
        mcps: [],
        use_refinement_rubric: false,
        members: ["lead"],
        runs: ["mac/run-1"],
        team_timeout_seconds: 600,
      },
      fields: [],
      roles: [],
      time_limits_help: "",
      actions: [{ id: "start", label: "Build from this map" }],
      refused: null,
      ...over,
    },
  };
}

it("offers Build from this map on a completed map-only eval and links to ?map=", async () => {
  const { made, settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  made.buildForm = { body: buildFormDoc() };
  await settleMap(mapDocument([]).map);
  const link = await screen.findByRole("link", { name: "Build from this map" });
  expect(link).toHaveAttribute("href", `/tasks/workflows/${WF_ID}/rounds/${ROUND_ID}/eval?map=${EVAL}`);
});

it("shows the refusal sentence instead of Build from this map when the map no longer fits", async () => {
  const { made, settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  made.buildForm = {
    body: buildFormDoc({
      mapped: null,
      actions: [],
      refused: { code: "map_changed", summary: "The saved map no longer matches its inputs. Map the workflow again." },
    }),
  };
  await settleMap(mapDocument([]).map);
  const refusal = await screen.findByText("The saved map no longer matches its inputs. Map the workflow again.");
  expect(refusal).toHaveClass("text-warn");
  expect(screen.queryByRole("link", { name: "Build from this map" })).not.toBeInTheDocument();
});

it("keeps the map readable on a build-form outage and recovers on Retry", async () => {
  const user = userEvent.setup();
  const { made, settleMap } = mapPage({ status: "done", map_only: true, actions: [] });
  made.buildForm = { status: 503, body: { detail: "Refinement is unavailable." } };
  await settleMap(mapDocument([]).map);
  expect(await screen.findByText("Could not check whether this map can be built from.")).toBeInTheDocument();
  made.buildForm = { body: buildFormDoc() };
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("link", { name: "Build from this map" })).toBeInTheDocument();
});

it("does not query build-form or offer Build from this map on a failed build eval", async () => {
  const { made, settleMap } = mapPage({ status: "failed", map_only: false, actions: [] });
  made.buildForm = { body: buildFormDoc() };
  await settleMap(mapDocument([]).map);
  expect(made.buildFormReads).toBe(0);
  expect(screen.queryByRole("link", { name: "Build from this map" })).not.toBeInTheDocument();
});
