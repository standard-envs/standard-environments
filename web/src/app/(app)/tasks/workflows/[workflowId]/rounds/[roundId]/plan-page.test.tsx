import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Profiler } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { PlanPageView } from "./plan-page";

// The page pushes an address after a send; `plan-actions.test.tsx` watches which.
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const ROUND = "shop-web-1";
const AT = "2026-12-23T10:00:00Z";
const NOTICE = `refinement:${WF}:${ROUND}`;

/** A plan as a planner writes one; R2's text and what follows it differ by version. */
function planText(r2 = "Text of R2.", more = "") {
  return `# Plan for the checkout tests
Intro line.
## Findings
### R1 Retry the failed call
Text of R1.
### R2 Name the check
${r2}${more}`;
}

/** Where `planText`'s headings are, as the service counts them: lines from 0. */
const POINTS = [
  { item: "Findings", line: 2, heading: "Findings" },
  { item: "R1", line: 3, heading: "R1 Retry the failed call" },
  { item: "R2", line: 5, heading: "R2 Name the check" },
];

/** The comment button's record: on while the plan is not approved. */
function commentAction(enabled = true) {
  return { id: "comment", label: "Comment", enabled, why_not: enabled ? null : "The plan is already approved.", input: [] };
}

interface Shape {
  status?: string;
  texts?: readonly string[];
  points?: readonly (readonly { item: string; line: number; heading: string }[])[];
  withheld?: Record<number, string>;
  approved?: number | null;
  problem?: string | null;
  failure?: string | null;
  actions?: unknown[];
  comments?: readonly { id: string; state: "draft" | "sent" | "answered"; item: string | null; text: string; answer?: string | null; withheld?: string }[];
}

/** A round's three steps as the service writes them, none begun past the plan. */
const STAGES = ["plan", "build", "pull_request"].map((label, position) => (
  { label, position, status: position === 0 ? "done" : "waiting", started_at: null, ended_at: null }
));

/** One round's document in the service's record format. */
function roundDoc({ status = "plan_ready", texts = [planText()], points, withheld = {}, approved = null, problem = null, failure = null, actions = [commentAction()], comments = [] }: Shape = {}) {
  /** A note as the service shapes one, or none. */
  const note = (summary: string | null | undefined) => (summary ? { code: "made_up", summary } : null);
  return {
    format: 1,
    rounds: [{ id: ROUND, kind: "lane", workflow: WF, lane: "web", run: "run-0412", status, stages: STAGES, failure: note(failure), actions: [], group: null, sources: [] }],
    plans: texts.length === 0 ? [] : [{
      round: ROUND,
      versions: texts.map((_, at) => ({ version: at + 1, source: at === 0 ? "draft" : "revised", at: AT, withheld: note(withheld[at + 1]) })),
      approved,
      problem: note(problem),
      actions,
    }],
    plan_texts: texts.flatMap((text, at) => (withheld[at + 1] ? [] : [{ round: ROUND, version: at + 1, text, points: points?.[at] ?? POINTS }])),
    comments: comments.map((comment) => ({ round: ROUND, id: comment.id, state: comment.state, at: AT, sent_at: null, answered_at: null, withheld: note(comment.withheld) })),
    comment_texts: comments.map((comment) => ({ round: ROUND, id: comment.id, item: comment.item, text: comment.text, answer: comment.answer ?? null })),
    pull_requests: [],
  };
}

type Answer = { status?: number; body: unknown };

/** Stand in for the app's round read and comment route. */
function app(first: Answer = { body: roundDoc() }) {
  const made = {
    read: first,
    reads: 0,
    saves: [] as { item: string; text: string }[],
    /** What the next save answers; by default the draft is kept and the round is read back. */
    onSave: (sent: { item: string; text: string }): Answer | Promise<Answer> => {
      made.read = { body: roundDoc({ comments: sent.text ? [{ id: "C1", state: "draft", item: sent.item, text: sent.text }] : [] }) };
      return made.read;
    },
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input), "http://localhost");
    const base = `/refinement/workflows/${WF}/rounds/${ROUND}`;
    let answer: Answer;
    if (pathname.endsWith(base) && (init?.method ?? "GET") === "GET") {
      made.reads += 1;
      answer = made.read;
    } else if (pathname.endsWith(`${base}/comments`) && init?.method === "POST") {
      const sent = JSON.parse(String(init.body)) as { item: string; text: string };
      made.saves.push(sent);
      answer = await made.onSave(sent);
    } else {
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
    }
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return made;
}

/** The app's own read of the workflow's folder. */
function folder({ owner = USER, setUp = true } = {}) {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: owner, name: "shop", created_at: AT, groups: [], refinement: setUp ? { repository: null } : null,
  });
}

/** Mount the page inside the tab's live stream. */
function renderPlan() {
  const { Wrapper } = liveWrapper();
  return render(<PlanPageView workflowId={WF} roundId={ROUND} />, { wrapper: Wrapper });
}

/** One point's part of the page. */
function point(name: string) {
  return screen.findByRole("region", { name });
}

/** Open the comment box on *item* and give it. */
async function openBox(user: ReturnType<typeof userEvent.setup>, item: string) {
  await user.click(within(await point(item)).getByRole("button", { name: `Comment on ${item}` }));
  return screen.getByRole<HTMLTextAreaElement>("textbox", { name: `Your comment on ${item}` });
}

/** The box on *item*, which is already there. */
function box(item: string) {
  return screen.findByRole<HTMLTextAreaElement>("textbox", { name: `Your comment on ${item}` });
}

/** Tell the page that the round changed, and wait until it has read it again. */
async function notice(made: ReturnType<typeof app>, subject = NOTICE) {
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  const before = made.reads;
  act(() => emitChange([subject]));
  await waitFor(() => expect(made.reads).toBeGreaterThan(before));
}

/** The unsaved comments this browser holds. */
function kept() {
  return Object.keys(window.localStorage).filter((key) => key.startsWith("ge.plan-comment."));
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  folder();
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

// Break: a box fed from the server's data, or rows rebuilt for a new version.
it("keeps what is half typed, in the same box and with focus, when a new version arrives", async () => {
  const user = userEvent.setup();
  const made = app();
  renderPlan();
  const typing = await openBox(user, "R2");
  await user.type(typing, "half a sen");

  made.read = { body: roundDoc({ texts: [planText(), planText("R2 now says more.")] }) };
  await notice(made);

  expect(await within(await point("R2")).findByText("R2 now says more.")).toBeInTheDocument();
  expect(await box("R2")).toBe(typing);
  expect(typing).toHaveValue("half a sen");
  expect(typing).toHaveFocus();
  expect(made.saves).toEqual([]);
});

// Break: typed text not kept past the page, or never cleared once it is saved.
it("brings unsaved text back after the page is left, and forgets it once saved", async () => {
  const user = userEvent.setup();
  const made = app();
  const first = renderPlan();
  await user.type(await openBox(user, "R1"), "keep the log line");
  first.unmount();
  expect(made.saves).toEqual([]);

  renderPlan();
  const back = await box("R1");
  expect(back).toHaveValue("keep the log line");
  expect(within(await point("R1")).getByRole("status")).toHaveTextContent("Not saved yet");

  await user.click(within(await point("R1")).getByRole("button", { name: "Save comment" }));
  await waitFor(async () => expect(within(await point("R1")).getByRole("status")).toHaveTextContent("Saved, not sent"));
  expect(made.saves).toEqual([{ item: "R1", text: "keep the log line" }]);
  expect(kept()).toEqual([]);
});

// Break: the key holds no user, so the next person on this browser reads the last one's words.
it("never shows one person's unsaved text to another on the same browser", async () => {
  const user = userEvent.setup();
  app();
  const first = renderPlan();
  await user.type(await openBox(user, "R1"), "mine alone");
  first.unmount();
  cleanup();

  identityStore.setIdentity(identityStore.PRESETS.admin);
  renderPlan();
  await point("R1");
  expect(screen.queryByDisplayValue("mine alone")).not.toBeInTheDocument();
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
});

// Break: the box reset when a save is refused or lost, or a second try sending something else.
it("keeps the text and says why when a save is refused or gets no answer", async () => {
  const user = userEvent.setup();
  const made = app();
  made.onSave = () => ({ status: 409, body: { detail: "The plan is already approved." } });
  renderPlan();
  await user.type(await openBox(user, "R1"), "one more retry{Control>}{Enter}{/Control}");

  const r1 = within(await point("R1"));
  expect(await r1.findByRole("alert")).toHaveTextContent("The plan is already approved.");
  expect(await box("R1")).toHaveValue("one more retry");

  made.onSave = () => ({ status: 503, body: { detail: "Refinement is unavailable. Try again later." } });
  await user.click(r1.getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(r1.getByRole("alert")).toHaveTextContent("Refinement is unavailable. Try again later."));
  expect(await box("R1")).toHaveValue("one more retry");
  expect(made.saves).toEqual([{ item: "R1", text: "one more retry" }, { item: "R1", text: "one more retry" }]);
});

// Break: a save that finds no round read as an outage, with a Try again that can never work.
it("says the plan is gone, not that refinement is down, when a save finds no round", async () => {
  const user = userEvent.setup();
  const made = app();
  made.onSave = () => {
    made.read = { status: 404, body: { detail: "Plan not found" } };
    return made.read;
  };
  folder();
  renderPlan();
  await user.type(await openBox(user, "R1"), "late words{Control>}{Enter}{/Control}");

  expect(await screen.findByText("This plan was not found.")).toBeInTheDocument();
  expect(screen.queryByText("Refinement is unavailable. Try again later.")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
});

// Break: a re-read writing over what is being typed, or a silent overwrite of a comment saved elsewhere.
it("shows both when the saved comment changes under unsaved text, and saves neither by itself", async () => {
  const user = userEvent.setup();
  const made = app({ body: roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text: "first words" }] }) });
  renderPlan();
  const typing = await box("R1");
  await user.type(typing, " and more");

  made.read = { body: roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text: "written elsewhere" }] }) };
  await notice(made);

  const r1 = within(await point("R1"));
  expect(await r1.findByText("written elsewhere")).toBeInTheDocument();
  expect(typing).toHaveValue("first words and more");
  await user.click(document.body);
  expect(made.saves).toEqual([]);

  await user.click(r1.getByRole("button", { name: "Use the saved one" }));
  expect(typing).toHaveValue("written elsewhere");
  expect(made.saves).toEqual([]);
});

// Break: the box removed, and the typed words with it, when the plan is approved in another tab.
it("keeps typed text readable, saves nothing and can discard it once the plan is approved", async () => {
  const user = userEvent.setup();
  const made = app();
  const first = renderPlan();
  const typing = await openBox(user, "R2");
  await user.type(typing, "too late");

  made.read = { body: roundDoc({ approved: 1, actions: [commentAction(false)] }) };
  await notice(made);

  const r2 = within(await point("R2"));
  expect(await r2.findByText("This plan was approved, so this comment can't be saved.")).toBeInTheDocument();
  expect(await box("R2")).toHaveValue("too late");
  expect(typing).toHaveAttribute("readonly");
  await user.click(typing);
  await user.click(document.body);
  expect(made.saves).toEqual([]);
  expect(screen.getByText("Version 1 is approved.")).toBeInTheDocument();

  await user.click(r2.getByRole("button", { name: "Discard" }));
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  first.unmount();
  expect(kept()).toEqual([]);
});

// Break: old drafts piling up in the browser after a round is closed and seen (ruling on D3).
it("drops the stored copy of a closed round's text once it has been shown", async () => {
  const user = userEvent.setup();
  const made = app();
  const first = renderPlan();
  await user.type(await openBox(user, "R2"), "typed before approval");
  first.unmount();
  made.read = { body: roundDoc({ approved: 1, actions: [commentAction(false)] }) };

  const second = renderPlan();
  expect(await box("R2")).toHaveValue("typed before approval");
  await waitFor(() => expect(kept()).toEqual([]));
  second.unmount();

  renderPlan();
  await point("R2");
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
});

// Break: a comment or a draft dropped with the point it was on.
it("keeps the comments and the draft of a point that a new version removes", async () => {
  const user = userEvent.setup();
  const comments = [
    { id: "C1", state: "answered" as const, item: "R2", text: "why R2?", answer: "Because of R1." },
  ];
  const made = app({ body: roundDoc({ comments }) });
  renderPlan();
  await user.type(await openBox(user, "R2"), "still thinking");

  const without = "# Plan for the checkout tests\nIntro line.\n## Findings\n### R1 Retry the failed call\nText of R1.";
  made.read = { body: roundDoc({ texts: [planText(), without], points: [POINTS, POINTS.slice(0, 2)], comments }) };
  await notice(made);

  const gone = within(await screen.findByRole("region", { name: "On points no longer in this plan" }));
  expect(gone.getByText("why R2?")).toBeInTheDocument();
  expect(gone.getByText("Because of R1.")).toBeInTheDocument();
  expect(gone.getByRole("textbox", { name: "Your comment on R2" })).toHaveValue("still thinking");
});

// Break: two saves of one point in flight at once, so the older text can land last.
it("sends a point's second save only once the first has answered", async () => {
  const user = userEvent.setup();
  const made = app();
  let answerFirst: (answer: Answer) => void = () => {};
  made.onSave = () => new Promise<Answer>((resolve) => { answerFirst = resolve; });
  renderPlan();
  const typing = await openBox(user, "R1");
  await user.type(typing, "first{Control>}{Enter}{/Control}");
  await waitFor(() => expect(made.saves).toHaveLength(1));
  await user.type(typing, " then second{Control>}{Enter}{/Control}");
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(made.saves).toHaveLength(1);

  made.onSave = (sent) => ({ body: roundDoc({ comments: [{ id: "C1", state: "draft", item: sent.item, text: sent.text }] }) });
  act(() => answerFirst({ body: roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text: "first" }] }) }));
  await waitFor(() => expect(made.saves.map((save) => save.text)).toEqual(["first", "first then second"]));
  await waitFor(async () => expect(within(await point("R1")).getByRole("status")).toHaveTextContent("Saved, not sent"));
  expect(typing).toHaveValue("first then second");
});

// Break: a box drawn from who owns the folder, not from what the record offers.
it("draws comment controls only where the record offers to comment", async () => {
  const comments = [{ id: "C1", state: "sent" as const, item: "R1", text: "is this right?" }];
  app({ body: roundDoc({ actions: [], comments }) });
  renderPlan();
  expect(within(await point("R1")).getByText("is this right?")).toBeInTheDocument();
  expect(within(await point("R1")).getByText("Sent to the planner.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Comment/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
});

// Break: a point that is only its heading offering a comment, or the text before the first point offering none.
it("offers a comment on the whole plan and on every point with text of its own", async () => {
  app();
  renderPlan();
  await point("R1");
  expect(screen.getByRole("button", { name: "Comment on the whole plan" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Comment on R2" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Comment on Findings" })).not.toBeInTheDocument();
});

// Break: a button reading only "Comment" above a plan that opens with a heading, so about nothing in sight.
it("says on the button itself that a comment is on the whole plan", async () => {
  app({ body: roundDoc({ texts: ["## Findings\nText."], points: [[{ item: "Findings", line: 0, heading: "Findings" }]] }) });
  renderPlan();
  const button = await screen.findByRole("button", { name: "Comment on the whole plan" });
  expect(button).toHaveTextContent("Comment on the whole plan");
});

// Break: a second heading parser in the app: the record's lines alone say where a point starts.
it("cuts the text where the record says, not where headings are", async () => {
  const text = "Before.\n### R1 Cut here\nOne.\n### Not a point\nStill R1.";
  app({ body: roundDoc({ texts: [text], points: [[{ item: "R1", line: 1, heading: "R1 Cut here" }]] }) });
  renderPlan();
  const r1 = await point("R1");
  expect(within(r1).getByText("Still R1.")).toBeInTheDocument();
  expect(within(await point("Whole plan")).getByText("Before.")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Not" })).not.toBeInTheDocument();
});

// Break: versions compared by position, so a reordered point reads as changed.
it("compares versions point by point, and shows an older one read-only", async () => {
  const user = userEvent.setup();
  const older = "Intro.\n### R1 Retry\nSame.\n### R2 Name\nOld words.\n### R4 Gone\nLeft behind.";
  const newer = "Intro.\n### R2 Name\nNew words.\n### R1 Retry\nSame.\n### R3 Added\nFresh.";
  /** A point as a record lists it. */
  const at = (item: string, line: number) => ({ item, line, heading: item });
  app({ body: roundDoc({
    texts: [older, newer],
    points: [[at("R1", 1), at("R2", 3), at("R4", 5)], [at("R2", 1), at("R1", 3), at("R3", 5)]],
  }) });
  renderPlan();

  expect(within(await point("R2")).getByText("Changed")).toBeInTheDocument();
  expect(within(await point("R2")).getByText("What version 1 said")).toBeInTheDocument();
  expect(within(await point("R2")).getByText("Old words.")).toBeInTheDocument();
  expect(within(await point("R3")).getByText("New")).toBeInTheDocument();
  expect(within(await point("R1")).queryByText(/^(New|Changed)$/)).not.toBeInTheDocument();
  expect(screen.getByText("Removed since version 1: R4")).toBeInTheDocument();

  await user.selectOptions(screen.getByRole("combobox", { name: "Show version" }), "1");
  expect(within(await point("R2")).getByText("Old words.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Comment on R/ })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Comment on the newest version" }));
  expect(screen.getByRole("button", { name: "Comment on R2" })).toBeInTheDocument();
});

// Break: a version the service keeps back shown as an empty plan, with no reason.
it("says why a version has no text", async () => {
  app({ body: roundDoc({ withheld: { 1: "This version's text is kept back." } }) });
  renderPlan();
  expect(await screen.findByText("This version's text is kept back.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Comment/ })).not.toBeInTheDocument();
});

// Break: the plan on screen compared with a version nobody can read, so that version's reason reads as
// the shown plan's, and nothing is marked.
it("compares with the last version that can be read, not with a kept-back one", async () => {
  const user = userEvent.setup();
  const reason = "This version's text is kept back.";
  app({ body: roundDoc({ texts: [planText("Old words."), "kept back", planText("New words.")], withheld: { 2: reason } }) });
  renderPlan();

  expect(within(await point("R2")).getByText("Changed")).toBeInTheDocument();
  expect(within(await point("R2")).getByText("What version 1 said")).toBeInTheDocument();
  expect(screen.queryByText(reason)).not.toBeInTheDocument();
  const against = screen.getByRole("combobox", { name: "Compare with" });
  expect(within(against).getAllByRole("option").map((option) => option.textContent)).toEqual(["Nothing", "Version 1"]);

  await user.selectOptions(screen.getByRole("combobox", { name: "Show version" }), "2");
  expect(screen.getByText(reason)).toBeInTheDocument();
});

// Break: a model's image link fetched, or a script or data link left clickable, or HTML run.
it("fetches no image, links no script or data address and shows HTML as text", async () => {
  const text = [
    "![pixel](https://example.com/a.png)",
    "[run](javascript:alert(1)) and [blob](data:text/html;base64,PHA+) and [docs](https://example.com/docs)",
    "<img src=x onerror=alert(1)>",
  ].join("\n\n");
  app({ body: roundDoc({ texts: [text], points: [[]] }) });
  const { container } = renderPlan();
  await point("Whole plan");
  expect(container.querySelector("img")).toBeNull();
  expect(screen.getByText("[image: pixel]")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "docs" })).toHaveAttribute("href", "https://example.com/docs");
  // Not drawn as links at all: their addresses are dropped, so nothing should look as if it leads somewhere.
  for (const words of ["run", "blob"]) expect(screen.getByText(words).closest("a")).toBeNull();
  expect(screen.getByText(/<img src=x onerror=alert\(1\)>/)).toBeInTheDocument();
});

// Break: the page calling the service where refinement is off.
it("is not there where refinement is not set up, and asks for nothing", async () => {
  folder({ setUp: false });
  const made = app();
  renderPlan();
  expect(await screen.findByText("This page was not found.")).toBeInTheDocument();
  expect(made.reads).toBe(0);
});

it.each([
  [404, "This plan was not found."],
  [503, "Refinement is unavailable. Try again later."],
  [500, "Could not load this plan."],
])("says what a %s answer means", async (status, words) => {
  app({ status, body: { detail: "no" } });
  renderPlan();
  expect(await screen.findByText(words)).toBeInTheDocument();
});

// Break: a later failed read blanking a plan that was on screen.
it("keeps the plan on screen when a later read fails", async () => {
  const made = app();
  renderPlan();
  await point("R1");
  made.read = { status: 503, body: { detail: "no" } };
  await notice(made);
  expect(await screen.findByText("Could not refresh this plan.")).toBeInTheDocument();
  expect(screen.getByText("Text of R1.")).toBeInTheDocument();
});

// Break: the whole workflow's notices re-reading a document of hundreds of kilobytes.
it("reads again on its own round's notice only", async () => {
  const made = app();
  renderPlan();
  await point("R1");
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  const before = made.reads;
  expect(streamSubjects()).not.toContain(`refinement:${WF}`);
  act(() => emitChange([`refinement:${WF}:another-round`]));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(made.reads).toBe(before);
  await notice(made);
});

it.each([
  [{ status: "planning", texts: [] }, "The plan appears here when it is written.", "Planning"],
  [{ status: "plan_failed", texts: [], failure: "The planner stopped." }, "The planner stopped.", "Plan failed"],
  [{ status: "built", texts: [] }, "This round has no plan.", "Built"],
  [{ status: "planning" }, "Being revised.", "Planning"],
  [{ status: "plan_ready", problem: "The revision stopped." }, "The revision stopped.", null],
])("says where the round stands: %o", async (shape, words, chip) => {
  app({ body: roundDoc(shape) });
  renderPlan();
  expect(await screen.findByText(words)).toBeInTheDocument();
  if (chip) expect(screen.getByText(chip)).toBeInTheDocument();
  else expect(screen.queryByText("Plan ready for review")).not.toBeInTheDocument();
});

// Break: Escape wiping words, or leaving an empty box open with focus lost.
it("closes only an empty box on Escape, and gives focus back to its button", async () => {
  const user = userEvent.setup();
  const made = app();
  renderPlan();
  const typing = await openBox(user, "R1");
  fireEvent.keyDown(typing, { key: "Escape" });
  expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Comment on R1" })).toHaveFocus();

  const again = await openBox(user, "R1");
  await user.type(again, "words");
  fireEvent.keyDown(again, { key: "Escape" });
  expect(again).toBeInTheDocument();
  expect(again).toHaveValue("words");
  expect(made.saves).toEqual([]);
});

// Break: an emptied box not removing the saved draft, or an untouched one sending a request.
it("removes a saved comment when its box is emptied, and sends nothing for an untouched one", async () => {
  const user = userEvent.setup();
  const made = app({ body: roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text: "old" }] }) });
  renderPlan();
  const typing = await box("R1");
  await user.click(typing);
  await user.click(document.body);
  expect(made.saves).toEqual([]);

  await user.clear(typing);
  await user.click(document.body);
  await waitFor(() => expect(made.saves).toEqual([{ item: "R1", text: "" }]));
  await waitFor(() => expect(screen.queryByRole("textbox")).not.toBeInTheDocument());
});

// Break: the line under a box calling saved words unsaved until the browser's copy of them is dropped.
it("never says Not saved yet while there is nothing to save, not for one commit", async () => {
  /** A round holding *text* as the saved draft on R1. */
  const saved = (text: string) => roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text }] });
  const made = app({ body: saved("old") });
  let odd = 0;
  // Called at every commit, before the effects that follow it.
  const check = () => {
    const save = [...document.querySelectorAll("button")].find((button) => button.textContent === "Save comment");
    const state = document.querySelector('section[aria-label="R1"] [role="status"]')?.textContent;
    if (save?.disabled && state === "Not saved yet") odd += 1;
  };
  const { Wrapper } = liveWrapper();
  render(<Profiler id="plan" onRender={check}><PlanPageView workflowId={WF} roundId={ROUND} /></Profiler>, { wrapper: Wrapper });

  fireEvent.change(await box("R1"), { target: { value: "the same words" } });
  const state = within(await point("R1")).getByRole("status");
  expect(state).toHaveTextContent("Not saved yet");
  // Another tab saves those very words.
  made.read = { body: saved("the same words") };
  await notice(made);
  await waitFor(() => expect(state).toHaveTextContent("Saved, not sent"));
  expect(odd).toBe(0);
});

// Break: a plan headed by its run's folder, a date and a session's id, not the name the run has on its page.
it("heads the plan with the run's name, not the folder the service knows it by", async () => {
  const body = roundDoc();
  Object.assign(body.rounds[0]!, { run: "2026-12-23-101500-ab12cd34", run_name: "nightly" });
  app({ body });
  renderPlan();
  await point("R1");
  expect(screen.getByRole("heading", { name: "web · nightly" })).toBeInTheDocument();
});

it("heads a master's plan with its group and links each plan it drew from", async () => {
  folder();
  const body = roundDoc();
  Object.assign(body.rounds[0], {
    kind: "master", lane: null, run: null, group: 2,
    sources: [{ lane: "web", run: "f-web", run_name: "nightly", round: "web-1" }, { lane: null, run: null, round: "m1" }],
  });
  app({ body });
  renderPlan();
  expect(await screen.findByRole("heading", { name: "Master plan of group 2" })).toBeInTheDocument();
  expect(screen.getByText(/Drawn from/)).toHaveTextContent("Drawn from web (nightly) · An earlier master plan");
  expect(screen.getByRole("link", { name: "web (nightly)" })).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/web-1`);
  expect(screen.getByRole("link", { name: "An earlier master plan" })).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/m1`);
});

it("links a lane's plan to the master plan once it went into one, and not before", async () => {
  folder();
  app({ body: roundDoc({ status: "plan_ready" }) });
  renderPlan();
  await point("R1");
  expect(screen.queryByRole("link", { name: "See the master plan" })).toBeNull();
  cleanup();
  app({ body: roundDoc({ status: "plan_in_master" }) });
  renderPlan();
  expect(await screen.findByRole("link", { name: "See the master plan" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
});

it("shows an owner whom Settings, Plugins leaves out the plan and its comments, and no button", async () => {
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: "off" });
  const offered = [["revise", "Send comments"], ["edit", "Edit the text"], ["approve", "Approve and build"]]
    .map(([id, label]) => ({ id, label, enabled: true, why_not: null, input: [] }));
  app({ body: roundDoc({ actions: [commentAction(), ...offered], comments: [{ id: "C1", state: "sent", item: "R1", text: "Keep the log line." }] }) });
  renderPlan();

  expect(await screen.findByText("Keep the log line.")).toBeVisible();
  expect(screen.getByText("Text of R2.")).toBeVisible();
  expect(screen.queryAllByRole("button", { name: /Comment|Send|Edit|Approve/ })).toEqual([]);
});
