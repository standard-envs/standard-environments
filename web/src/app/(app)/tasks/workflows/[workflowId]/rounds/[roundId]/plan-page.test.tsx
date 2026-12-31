import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Profiler } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import { DatasetRequestError } from "@/data/dataset-client";
import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, markReady, streamSubjects } from "@/lib/live-events.test-support";

import PlanPage from "./page";
import { PlanPageView } from "./plan-page";

// The page pushes an address after a send; `plan-actions.test.tsx` watches which.
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const ROUND = "shop-web-1";
const AT = "2026-12-23T10:00:00Z";
const NOTICE = `refinement:${WF}:${ROUND}`;
const ORIGINAL = { full_name: "acme/original", folder: "evals/shop", commit: "1234abc" + "d".repeat(33) };
const LOCATION = {
  details: [{ round: ROUND, app_round_id: "4576d795-72b3-5c29-ad66-320a4b334f38", plan_versions: 1 }],
  round_repository: ORIGINAL,
};
/** The selected version and the round's approval share a line but have distinct colors. */
function expectVersion(version: string, approval: string, color: string) {
  const line = screen.getByText(version, { exact: false });
  expect(line).toBeVisible();
  expect(line).toHaveTextContent(approval);
  expect(within(line).getByText(approval)).toHaveClass(color);
}

const ONE_VERSION = "1 plan version, not approved";
const ONE_VERSION_DETAIL = { ...LOCATION.details[0], plan_version_summary: ONE_VERSION };
const REVISION_FAILED = { code: "revision_failed", summary: "The revision failed. The plan is as it was before." };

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

type Note = { code?: string; summary: string };

interface Shape {
  status?: string;
  texts?: readonly string[];
  points?: readonly (readonly { item: string; line: number; heading: string }[])[];
  withheld?: Record<number, string>;
  approved?: number | null;
  problem?: string | Note | null;
  failure?: string | Note | null;
  actions?: unknown[];
  comments?: readonly { id: string; state: "draft" | "sent" | "answered"; item: string | null; text: string; answer?: string | null; withheld?: string }[];
  stages?: readonly { label: string; position: number; status: string; started_at: string | null; ended_at: string | null }[];
}

/** A round's three steps as the service writes them, none begun past the plan. */
const STAGES = ["plan", "build", "pull_request"].map((label, position) => (
  { label, position, status: position === 0 ? "done" : "waiting", started_at: null, ended_at: null }
));

/** One round's document in the service's record format. */
function roundDoc({ status = "plan_ready", stages = STAGES, texts = [planText()], points, withheld = {}, approved = null, problem = null, failure = null, actions = [commentAction()], comments = [] }: Shape = {}) {
  /** A note as the service shapes one, or none. */
  const note = (value: string | Note | null | undefined) => {
    if (!value) return null;
    return typeof value === "string" ? { code: "made_up", summary: value } : value;
  };
  return {
    format: 1,
    rounds: [{ id: ROUND, kind: "lane", workflow: WF, lane: "web", run: "run-0412", status, stages, failure: note(failure), actions: [], group: null, sources: [] }],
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
    read: first as Answer | Promise<Answer>,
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
    if (pathname.toLowerCase().endsWith(base) && (init?.method ?? "GET") === "GET") {
      made.reads += 1;
      answer = await made.read;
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

it("loads round logs on click and removes them when ownership changes", async () => {
  const made = app();
  renderPlan();
  await screen.findByText("Text of R2.");
  /** Count log requests separately from live plan reads. */
  const logs = () => vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes("/refinement-logs"));
  expect(logs()).toHaveLength(0);
  const button = screen.getByRole("button", { name: "Logs" });
  expect(button).toHaveAttribute("aria-expanded", "false");
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({
    format: 1,
    refinement_logs: {
      progress: [{ phase: "plan", at: AT, text: "Reading the task" }],
      activity: [{ phase: "build", text: "Stopped [redacted]" }],
      batch: { state: "FAILED", created_at: AT, timestamps: { RUNNING: "2026-12-23T10:01:00Z" } },
    },
  }));
  fireEvent.click(button);
  expect(await screen.findByText("Reading the task")).toBeVisible();
  expect(screen.getByText("Stopped [redacted]")).toBeVisible();
  expect(screen.getByText("FAILED")).toBeVisible();
  expect(screen.getByText("RUNNING")).toBeVisible();
  const panel = screen.getByRole("region", { name: "Refinement logs" });
  expect(Array.from(panel.querySelectorAll("time"), (time) => time.dateTime)).toEqual([AT, "2026-12-23T10:01:00Z", AT]);
  await notice(made);
  expect(logs()).toEqual([[`/api/ge/refinement/workflows/${WF}/refinement-logs?round_id=${ROUND}`,
    expect.objectContaining({ method: "GET", cache: "no-store" })]]);
  folder({ owner: "other" });
  act(() => emitChange([`trace_folder:${WF}`]));
  await waitFor(() => expect(button).not.toBeInTheDocument());
  expect(panel).not.toBeInTheDocument();
  expect(screen.queryByText("Logs")).toBeNull();
  expect(logs()).toHaveLength(1);
});

it("refreshes the shared round at an uppercase workflow link on its named notice", async () => {
  const made = app({ body: roundDoc({ texts: [planText("Original plan.")] }) });
  folder({ owner: "someone else" });
  const page = await PlanPage({
    params: Promise.resolve({ workflowId: WF.toUpperCase(), roundId: ROUND }),
    searchParams: Promise.resolve({ from: "refinements" }),
  });
  const { client, Wrapper } = liveWrapper();
  render(page, { wrapper: Wrapper });
  expect(await screen.findByText("Original plan.")).toBeInTheDocument();
  expect(screen.queryByText("Logs")).toBeNull();
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).includes("/refinement-logs"))).toBe(false);
  await act(async () => markReady(["trace_folder:" + WF, NOTICE]));
  await waitFor(() => expect(client.isFetching()).toBe(0));

  const before = made.reads;
  made.read = { body: roundDoc({ texts: [planText("Updated plan.")] }) };
  await act(async () => emitChange([NOTICE.replace(WF, "f0000000-0000-4000-8000-000000000099")]));
  expect(made.reads).toBe(before);
  await act(async () => emitChange([NOTICE]));
  expect(made.reads).toBe(before + 1);
  expect(await screen.findByText("Updated plan.")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /^Comment/ })).toBeNull();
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
  expectVersion("Version 1 of 1", "Version 1 approved", "text-ok");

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
  expect(screen.getByRole("button", { name: "Comment on the whole plan" })).toHaveClass("text-accent");
  expect(screen.getByRole("button", { name: "Comment on R2" })).toHaveClass("text-accent");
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

it("shows the saved repository after relinking and keeps it through comment save and removal", async () => {
  const user = userEvent.setup();
  vi.mocked(tracesApi.fetchTraceFolder).mockResolvedValue({
    folder_id: WF, owner_id: USER, name: "shop", created_at: AT, groups: [],
    refinement: {
      repository: null,
      lane_repositories: new Map([["web", {
        full_name: "acme/relinked", folder: "other", linked_at: AT, source_id: "ae7e613e-c2a3-44ee-83cd-87c1659c84d4",
      }]]),
    },
  });
  const made = app({ body: { ...roundDoc(), ...LOCATION, details: [ONE_VERSION_DETAIL] } });
  renderPlan();
  const facts = within(await point("Round details"));
  expect(facts.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expectVersion("Version 1 of 1", "Not approved", "text-warn");
  const detailsToggle = facts.getByText("Round details & index");
  expect(detailsToggle).toHaveClass("text-accent");
  const detailsEl = detailsToggle.closest("details")!;
  expect(detailsEl).not.toHaveAttribute("open");
  await user.click(detailsToggle);
  expect(detailsEl).toHaveAttribute("open");
  expect(facts.getByText("Saved repository").nextElementSibling).toHaveTextContent("acme/original");
  expect(facts.getByText("Folder").nextElementSibling).toHaveTextContent("evals/shop");
  expect(facts.getByText("Commit").nextElementSibling).toHaveTextContent(/^1234abc$/);
  expect(facts.queryByRole("link")).toBeNull();
  expect(screen.queryByText(/relinked|ae7e613e/)).toBeNull();
  const reads = made.reads;
  const typing = await openBox(user, "R1");
  await user.type(typing, "Check{Control>}{Enter}{/Control}");
  await screen.findByText("Saved, not sent");
  expect(facts.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  await user.clear(typing);
  await user.click(document.body);
  await waitFor(() => expect(screen.queryByRole("textbox")).toBeNull());
  expect(made.saves).toEqual([{ item: "R1", text: "Check" }, { item: "R1", text: "" }]);
  expect(facts.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(made.reads).toBe(reads);
  made.read = { body: roundDoc({ problem: "Revision failed." }) };
  await notice(made);
  await screen.findByText("Revision failed.");
  expect(screen.queryByText(/Saved repository|acme\/original|evals\/shop|1234abc/)).toBeNull();
});

it("does not restore the saved repository when a comment lands after a read without it", async () => {
  const user = userEvent.setup();
  const made = app({ body: { ...roundDoc(), ...LOCATION } });
  const reply = Promise.withResolvers<Answer>();
  made.onSave = () => reply.promise;
  renderPlan();
  await user.type(await openBox(user, "R1"), "Check{Control>}{Enter}{/Control}");
  await waitFor(() => expect(made.saves).toHaveLength(1));
  expect(screen.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  made.read = { body: roundDoc({ problem: "Revision failed." }) };
  await notice(made);
  await screen.findByText("Revision failed.");
  expect(screen.queryByText("Saved repository")).toBeNull();
  reply.resolve({ body: {
    ...roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text: "Check" }] }),
    round_repository: { ...ORIGINAL, full_name: "acme/hosted" },
  } });
  await screen.findByText("Saved, not sent");
  expect(screen.queryByText(/Saved repository|acme\//)).toBeNull();
});

it("drops the saved repository when a new viewer reads an older document", async () => {
  const made = app({ body: { ...roundDoc(), ...LOCATION } });
  renderPlan();
  await point("R1");
  expect(screen.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  made.read = { body: roundDoc({ actions: [], texts: [planText("Shared version.")] }) };
  act(() => identityStore.setIdentity(identityStore.PRESETS.lab));
  await screen.findByText("Shared version.");
  expect(screen.queryByText(/Saved repository|acme\/original/)).toBeNull();
});

it("shows saved round facts and the report index on the latest visible version", async () => {
  const user = userEvent.setup();
  const body = roundDoc({ texts: [planText(), planText("Revised text.")] });
  Object.assign(body.rounds[0], { created_at: AT });
  app({ body: {
    ...body,
    details: [{
      round: ROUND, app_round_id: "f0000000-0000-4000-8000-000000000031", plan_versions: 2,
      number: 3, tree: "session-checkout", work_run: "work-checkout", input_run: "f0000000-0000-4000-8000-000000000044",
      report_index: { entries: 0, items: 2, missing: 2 },
    }],
    detail_texts: [{ round: ROUND, title: "Checkout changes", goal: "Preserve retry history" }],
  } });
  renderPlan();

  await point("R2");
  expect(screen.getByText("Checkout changes")).toBeVisible();
  expect(screen.getByText(/Round 3/)).toBeVisible();
  expect(screen.getByText(/^Started /)).toHaveAttribute("dateTime", AT);
  expect(screen.getByText("Preserve retry history")).toBeVisible();
  expect(screen.getByRole("list", { name: "Steps" })).toHaveTextContent("Plan done");
  const detailsToggle = screen.getByText("Round details & index");
  const detailsEl = detailsToggle.closest("details")!;
  expect(detailsEl).not.toHaveAttribute("open");
  expect(screen.queryByText(ROUND)).not.toBeVisible();
  expect(screen.queryByText("work-checkout")).not.toBeVisible();
  expect(screen.queryByText("session-checkout")).not.toBeVisible();
  expect(screen.queryByText("f0000000-0000-4000-8000-000000000044")).not.toBeVisible();
  expect(screen.queryByText(/Report index ·/)).not.toBeVisible();
  await user.click(detailsToggle);
  expect(detailsEl).toHaveAttribute("open");
  expect(screen.getByText(ROUND)).toBeVisible();
  expect(screen.getByText("work-checkout")).toBeVisible();
  expect(screen.getByText("session-checkout")).toBeVisible();
  expect(screen.getByText("f0000000-0000-4000-8000-000000000044")).toBeVisible();
  expect(screen.getByText(/Report index ·/)).toHaveTextContent("0 entries · 2 items · 2 missing");
  const show = screen.getByRole("combobox", { name: "Show version" });
  await user.selectOptions(show, "1");
  expect(screen.queryByText(/Report index ·/)).toBeNull();
  await user.selectOptions(show, "2");
  expect(screen.getByText(/Report index ·/)).toBeVisible();
});

it("hides saved report counts while editing and restores them when reading", async () => {
  const user = userEvent.setup();
  const edit = { id: "edit", label: "Edit the text", enabled: true, why_not: null, input: [] };
  app({ body: {
    ...roundDoc({ actions: [edit, commentAction()] }),
    details: [{ ...LOCATION.details[0], report_index: { entries: 1, items: 2, missing: 1 } }],
  } });
  renderPlan();
  await user.click(await screen.findByText("Round details & index"));
  expect(screen.getByText(/Report index ·/)).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Edit the text" }));
  const editor = screen.getByRole("textbox", { name: "Plan text" });
  expect(screen.queryByText(/Report index ·/)).toBeNull();
  await user.type(editor, " New item.");
  expect(screen.getByText(ROUND)).toBeVisible();
  expect(screen.queryByText(/Report index ·/)).toBeNull();
  await user.click(screen.getByRole("button", { name: "Back to reading" }));
  expect(screen.getByText(/Report index ·/)).toHaveTextContent("1 entry · 2 items · 1 missing");
  expect(screen.getByText(/Report index ·/)).toBeVisible();
});

it("distinguishes a zero index from missing plan text and missing counts", async () => {
  const body = roundDoc({ texts: ["A short plan."], points: [[]] });
  const details = [{
    round: ROUND, app_round_id: "app-id", plan_versions: 1, report_index: { entries: 0, items: 0, missing: 0 },
  }];
  const made = app({ body: { ...body, details } });
  renderPlan();
  const detailsToggle = await screen.findByText("Round details & index");
  await userEvent.click(detailsToggle);
  expect(screen.getByText(/Report index ·/)).toHaveTextContent("0 entries · 0 items · 0 missing");
  await userEvent.click(screen.getByRole("button", { name: /^Saved Markdown/ }));
  made.read = { body: { ...body, details, plan_texts: [] } };
  await notice(made);
  expect(await screen.findByText("Plan text unavailable.")).toBeVisible();
  expect(screen.queryByText(/Report index ·/)).toBeNull();
  expect(screen.queryByRole("button", { name: /^Saved Markdown/ })).toBeNull();
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  made.read = { body };
  await notice(made);
  expect(await screen.findByText("A short plan.")).toBeVisible();
  expect(screen.getByRole("button", { name: /^Saved Markdown/ })).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByText(/Report index ·/)).toBeNull();
});

it("joins a comment reply by round and drops missing fields on the next notice", async () => {
  const user = userEvent.setup();
  const made = app();
  const saved = roundDoc({ comments: [{ id: "C1", state: "draft", item: "R1", text: "Check" }] });
  made.onSave = () => ({ body: {
    ...saved,
    details: [
      { ...ONE_VERSION_DETAIL, round: "other", work_run: "wrong-run", plan_version_summary: "Other summary" },
      { ...ONE_VERSION_DETAIL, report_index: { entries: 1, items: 2, missing: 1 } },
    ],
    detail_texts: [{ round: "other", title: "Other title" }, { round: ROUND, goal: "Saved goal" }],
    plan_texts: [{ ...saved.plan_texts[0], round: "other", text: "Wrong plan" }, ...saved.plan_texts],
    comment_texts: [{ ...saved.comment_texts[0], round: "other", text: "Wrong draft" }, ...saved.comment_texts],
  } });
  renderPlan();
  await point("R1");
  const reads = made.reads;
  await user.type(await openBox(user, "R1"), "Check{Control>}{Enter}{/Control}");
  expect(await screen.findByText("Saved goal")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expectVersion("Version 1 of 1", "Not approved", "text-warn");
  expect(made.reads).toBe(reads);
  await user.click(screen.getByText("Round details & index"));
  expect(screen.getByText(/Report index ·/)).toHaveTextContent("1 entry · 2 items · 1 missing");
  expect(screen.getByText("Text of R1.")).toBeVisible();
  expect(await box("R1")).toHaveValue("Check");
  expect(screen.queryByText(/Other summary|Other title|wrong-run|Wrong plan|Wrong draft/)).toBeNull();
  made.read = { body: roundDoc({ problem: "Revision failed." }) };
  await notice(made);
  expect(await screen.findByText("Revision failed.")).toBeVisible();
  expect(screen.queryByText(/plan version, not approved|Saved goal|Report index ·|Plan ready for review/)).toBeNull();
});

it("opens the exact saved Markdown with its UTF-8 byte count", async () => {
  const text = "\n# Café 🚀\r\n<strong>literal</strong>  \t\r\n";
  const made = app({ body: roundDoc({ texts: [text], points: [[]] }) });
  renderPlan();

  const button = await screen.findByRole("button", { name: "Saved Markdown · 1.md (44 bytes)" });
  expect(button).toHaveAttribute("aria-expanded", "false");
  button.focus();
  await userEvent.keyboard("{Enter}");

  const source = screen.getByRole("region", { name: "Saved Markdown source" });
  expect(source.textContent).toBe(text);
  expect(source.querySelector("strong")).toBeNull();
  expect(button).toHaveAttribute("aria-expanded", "true");
  await userEvent.keyboard(" ");
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  expect(made.reads).toBe(1);
  expect(made.saves).toHaveLength(0);
});

it("closes when the shown version changes and can open an empty saved version", async () => {
  const made = app({ body: roundDoc({ texts: ["", "Older words.", "Current words."], points: [[], [], []] }) });
  renderPlan();

  await userEvent.click(await screen.findByRole("button", { name: "Saved Markdown · 3.md (14 bytes)" }));
  const compare = screen.getByRole("combobox", { name: "Compare with" });
  await userEvent.selectOptions(compare, "1");
  expect(screen.getByRole("region", { name: "Saved Markdown source" }).textContent).toBe("Current words.");

  const show = screen.getByRole("combobox", { name: "Show version" });
  await userEvent.selectOptions(show, "1");
  const empty = screen.getByRole("button", { name: "Saved Markdown · 1.md (0 bytes)" });
  expect(empty).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  await userEvent.click(empty);
  expect(screen.getByRole("region", { name: "Saved Markdown source" }).textContent).toBe("");

  await userEvent.selectOptions(show, "3");
  expect(screen.getByRole("button", { name: "Saved Markdown · 3.md (14 bytes)" })).toHaveAttribute("aria-expanded", "false");
  expect(screen.getByRole("combobox", { name: "Compare with" })).toHaveValue("1");
  expect(made.reads).toBe(1);
  expect(made.saves).toHaveLength(0);
});

it("toggles the preview without replacing an unsaved comment box", async () => {
  const user = userEvent.setup();
  const made = app();
  renderPlan();
  const typing = await openBox(user, "R2");
  await user.type(typing, "unsaved comment");

  const button = screen.getByRole("button", { name: /^Saved Markdown/ });
  fireEvent.click(button);
  expect(screen.getByRole("region", { name: "Saved Markdown source" }).textContent).toBe(planText());
  fireEvent.click(button);
  expect(await box("R2")).toBe(typing);
  expect(typing).toHaveValue("unsaved comment");
  expect(made.reads).toBe(1);
  expect(made.saves).toHaveLength(0);
});

it("closes the preview when ownership or the round changes", async () => {
  app();
  const view = renderPlan();
  const name = /^Saved Markdown · 1\.md/;
  await userEvent.click(await screen.findByRole("button", { name }));

  folder({ owner: "other" });
  act(() => emitChange([`trace_folder:${WF}`]));
  await waitFor(() => expect(screen.getByRole("button", { name })).toHaveAttribute("aria-expanded", "false"));
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  await userEvent.click(screen.getByRole("button", { name }));

  const nextRound = "shop-web-2";
  const next = roundDoc({ actions: [], texts: ["Another round."], points: [[]] });
  next.rounds[0].id = nextRound;
  next.plans[0].round = nextRound;
  next.plan_texts[0].round = nextRound;
  vi.mocked(fetch).mockResolvedValueOnce(new Response(JSON.stringify(next)));
  view.rerender(<PlanPageView workflowId={WF} roundId={nextRound} />);

  const button = await screen.findByRole("button", { name: "Saved Markdown · 1.md (14 bytes)" });
  expect(button).toHaveAttribute("aria-expanded", "false");
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  await userEvent.click(button);
  expect(screen.getByRole("region", { name: "Saved Markdown source" }).textContent).toBe("Another round.");
});

it("keeps a withheld latest version separate from an earlier visible one", async () => {
  const body = roundDoc({ texts: [planText(), "Withheld"], withheld: { 2: "Version kept back." } });
  app({ body: {
    ...body,
    plan_texts: [...body.plan_texts, { round: "other", version: 2, text: "Other round", points: [] }],
    details: [{ round: ROUND, app_round_id: "app-id", plan_versions: 2 }],
  } });
  renderPlan();
  expect(await screen.findByText("Version kept back.")).toBeVisible();
  expect(screen.queryByText(/Text of R1|Other round|Report index/)).toBeNull();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Show version" }), "1");
  expect(screen.getByText("Text of R1.")).toBeVisible();
  expect(screen.queryByText(/Report index|Version kept back/)).toBeNull();
});

it.each([USER, "other"])("keeps the approval on withheld v3 when the reader selects v1 (owner %s)", async (owner) => {
  folder({ owner });
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: "off" });
  const summary = "3 plan versions, version 3 approved";
  const body = {
    ...roundDoc({
      texts: [planText(), "Withheld", "Withheld"],
      withheld: { 2: "Version kept back.", 3: "Version kept back." },
      approved: 3,
      actions: owner === USER ? [commentAction(false)] : [],
    }),
    details: [{ round: ROUND, plan_versions: 3, approved: 3, plan_version_summary: summary }],
  };
  const made = app({ body });
  renderPlanFrom(true);
  const reason = await screen.findByText("Version kept back.");
  expect(reason).toBeVisible();
  expect(screen.queryByRole("button", { name: /^Saved Markdown/ })).toBeNull();
  expect(screen.queryByText(summary)).toBeNull();
  expectVersion("Version 3 of 3", "Version 3 approved", "text-ok");
  expect(screen.queryByText(/Version 3 is approved\.|Text of R1\.|Report index ·/)).toBeNull();
  expect(screen.getByRole("heading", { name: "Build" })).toBeVisible();
  expect(screen.getByRole("link", { name: "Back to the list" })).toHaveAttribute("href", "/tasks?section=refinements");
  expect(screen.queryByRole("button", { name: "Approve and build" })).toBeNull();
  const show = screen.getByRole("combobox", { name: "Show version" });
  expect(show).toHaveValue("3");
  await userEvent.selectOptions(show, "1");
  expect(screen.getByText("Text of R1.")).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: /^Saved Markdown · 1\.md/ }));
  expect(screen.getByRole("region", { name: "Saved Markdown source" }).textContent).toBe(planText());
  expect(screen.queryByText(summary)).toBeNull();
  expectVersion("Version 1 of 3", "Version 3 approved", "text-ok");
  expect(screen.queryByText(/Version kept back|Report index ·/)).toBeNull();
  await userEvent.selectOptions(show, "3");
  expect(screen.queryByRole("button", { name: /^Saved Markdown/ })).toBeNull();
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  expect(made.reads).toBe(1);
  expect(made.saves).toHaveLength(0);
});

it("shows supplied shared facts before a plan exists and removes them after folder revocation", async () => {
  folder({ owner: "other" });
  app({ body: {
    ...roundDoc({ texts: [], status: "planning", actions: [] }),
    details: [{ round: ROUND, app_round_id: "app-id", plan_versions: 0, plan_version_summary: "0 plan versions, not approved" }],
    detail_texts: [{ round: ROUND, goal: "Submitted goal" }],
  } });
  renderPlan();
  expect(await screen.findByText("The plan appears here when it is written.")).toBeVisible();
  expect(screen.getByText("Submitted goal")).toBeVisible();
  expect(screen.getByText("0 plan versions, not approved")).toBeVisible();
  expect(screen.getByText("0 plan versions, not approved")).toHaveClass("text-warn");
  expect(screen.queryByText(/Report index/)).toBeNull();
  expect(screen.queryByRole("button")).toBeNull();
  vi.mocked(tracesApi.fetchTraceFolder).mockRejectedValue(new DatasetRequestError("Workflow not found", 404));
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByText("This workflow was not found.")).toBeVisible();
  expect(screen.queryByText("Submitted goal")).toBeNull();
  expect(screen.queryByText("0 plan versions, not approved")).toBeNull();
});

it("keeps the plan private when a folder refusal is followed by an outage", async () => {
  folder({ owner: "other" });
  app({ body: roundDoc({ actions: [] }) });
  renderPlan();
  await point("R1");
  const read = vi.mocked(tracesApi.fetchTraceFolder);
  read.mockRejectedValueOnce(new DatasetRequestError("Workflow not found", 404));
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByText("This workflow was not found.")).toBeVisible();
  read.mockRejectedValueOnce(new DatasetRequestError("Unavailable", 503));
  act(() => emitChange([`trace_folder:${WF}`]));
  expect(await screen.findByText("Could not load this workflow.")).toBeVisible();
  expect(screen.queryByText("Text of R1.")).toBeNull();
  expect(screen.queryByLabelText("Round details")).toBeNull();
});

it.each([401, 403, 404])("keeps a refused round hidden through a 503 until a successful read after %i", async (status) => {
  const made = app({ body: { ...roundDoc(), detail_texts: [{ round: ROUND, title: "Revoked title" }] } });
  renderPlan();
  await point("R1");
  await userEvent.click(screen.getByRole("button", { name: /^Saved Markdown/ }));
  made.read = { status, body: { detail: "Refused" } };
  await notice(made);
  await screen.findByText(/This plan was not found|Could not (load|refresh) this plan/);
  expect(screen.queryByText("Revoked title")).toBeNull();
  expect(screen.queryByRole("button", { name: /^Saved Markdown/ })).toBeNull();
  expect(screen.queryByRole("region", { name: "Saved Markdown source" })).toBeNull();
  made.read = { status: 503, body: { detail: "Unavailable" } };
  await notice(made);
  await screen.findByText(/Could not refresh this plan|Refinement is unavailable/);
  expect(screen.queryByText(/Revoked title|Text of R1/)).toBeNull();
  made.read = { body: { ...roundDoc(), detail_texts: [{ round: ROUND, title: "Fresh title" }] } };
  await notice(made);
  expect(await screen.findByText("Fresh title")).toBeVisible();
  expect(screen.getByRole("button", { name: /^Saved Markdown/ })).toHaveAttribute("aria-expanded", "false");
});

it("does not let a late comment reply restore a revoked plan", async () => {
  const user = userEvent.setup();
  const made = app({ body: { ...roundDoc(), ...LOCATION, details: [ONE_VERSION_DETAIL] } });
  const reply = Promise.withResolvers<Answer>();
  made.onSave = () => reply.promise;
  const { client, Wrapper } = liveWrapper();
  render(<PlanPageView workflowId={WF} roundId={ROUND} />, { wrapper: Wrapper });
  await user.type(await openBox(user, "R1"), "late{Control>}{Enter}{/Control}");
  expect(screen.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expectVersion("Version 1 of 1", "Not approved", "text-warn");
  await waitFor(() => expect(made.saves).toHaveLength(1));
  made.read = { status: 404, body: { detail: "Plan not found" } };
  await notice(made);
  expect(await screen.findByText("This plan was not found.")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  const answer = { body: { ...roundDoc(), details: [ONE_VERSION_DETAIL], detail_texts: [{ round: ROUND, goal: "Old goal" }] } };
  reply.resolve(answer);
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(screen.getByText("This plan was not found.")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expect(screen.queryByText(/Old goal|Text of R1|acme\/original/)).toBeNull();
  made.read = answer;
  await notice(made);
  expect(await screen.findByText("Old goal")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expectVersion("Version 1 of 1", "Not approved", "text-warn");
  expect(screen.queryByText("Saved repository")).toBeNull();
});

it("rejects a round with an unreadable timestamp before rendering it", async () => {
  const body = roundDoc();
  Object.assign(body.rounds[0], { created_at: "bad date" });
  app({ body });
  renderPlan();
  expect(await screen.findByText("Could not load this plan.")).toBeVisible();
});

it.each([{ id: "other" }, { workflow: "different-workflow" }])("rejects a round outside the requested scope %o", async (wrong) => {
  const body = roundDoc();
  Object.assign(body.rounds[0], wrong);
  app({ body });
  renderPlan();
  expect(await screen.findByText("Could not load this plan.")).toBeVisible();
  expect(screen.queryByText("Text of R1.")).toBeNull();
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
it("keeps the plan on screen through a delayed refresh and its failure", async () => {
  const made = app({ body: { ...roundDoc(), ...LOCATION, details: [ONE_VERSION_DETAIL] } });
  renderPlan();
  await point("R1");
  const reply = Promise.withResolvers<Answer>();
  made.read = reply.promise;
  await notice(made);
  expectVersion("Version 1 of 1", "Not approved", "text-warn");
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expect(screen.queryByText("Could not refresh this plan.")).toBeNull();
  reply.resolve({ status: 503, body: { detail: "no" } });
  expect(await screen.findByText("Could not refresh this plan.")).toBeInTheDocument();
  expect(screen.getByText("Text of R1.")).toBeInTheDocument();
  expect(screen.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(screen.queryByText(ONE_VERSION)).toBeNull();
  expectVersion("Version 1 of 1", "Not approved", "text-warn");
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
  [{ status: "planning", texts: [] }, "The plan appears here when it is written.", "Planning", "text-accent"],
  [{ status: "plan_failed", texts: [], failure: "The planner stopped." }, "The planner stopped.", "Plan failed", "text-err"],
  [{ status: "built", texts: [] }, "This round has no plan.", "Built", "text-warn"],
  [{ status: "planning" }, "Being revised.", "Planning", "text-accent"],
  [{ status: "plan_ready", problem: REVISION_FAILED }, REVISION_FAILED.summary, null, "text-err"],
])("says where the round stands: %o", async (shape, words, chip, color) => {
  app({ body: roundDoc(shape) });
  renderPlan();
  expect(await screen.findByText(words)).toHaveClass(color);
  expect(screen.queryByRole("link", { name: "Settings → Repositories" })).toBeNull();
  if (chip) expect(screen.getByText(chip)).toBeInTheDocument();
  else expect(screen.queryByText("Plan ready for review")).not.toBeInTheDocument();
});

it.each([USER, "other"])("preserves the saved target when a custom plan's repository changed (owner %s)", async (owner) => {
  folder({ owner });
  const summary = "The workflow is linked to another repository now.";
  const body = roundDoc({ status: "plan_failed", texts: [], failure: { code: "repository_changed", summary } });
  Object.assign(body.rounds[0], { kind: "custom", stages: [{ ...STAGES[0], status: "failed" }, ...STAGES.slice(1)] });
  const made = app({ body: { ...body, ...LOCATION } });
  renderPlan();
  expect(await screen.findByText(summary)).toBeInTheDocument();
  const settings = screen.queryByRole("link", { name: "Settings → Repositories" });
  if (owner === USER) expect(settings).toHaveAttribute("href", "/settings?section=repositories");
  else expect(settings).toBeNull();
  expect(screen.getByText("acme/original/evals/shop@1234abc")).toBeVisible();
  await userEvent.click(screen.getByText("Round details & index"));
  expect(screen.getByText(ORIGINAL.full_name)).toBeVisible();
  expect(screen.getByText(ORIGINAL.folder)).toBeVisible();
  expect(screen.getByText("1234abc")).toBeVisible();
  expect(made.reads).toBe(1);
  expect(made.saves).toEqual([]);
});

it.each([USER, "other"])("uses the signed code if a saved plan problem supplies one (owner %s)", async (owner) => {
  folder({ owner });
  const summary = "The linked repository can't be reached.";
  app({ body: roundDoc({ problem: { code: "repository", summary }, actions: [] }) });
  renderPlan();
  expect(await screen.findByText(summary)).toBeInTheDocument();
  const settings = screen.queryByRole("link", { name: "Settings → Repositories" });
  if (owner === USER) expect(settings).toHaveAttribute("href", "/settings?section=repositories");
  else expect(settings).toBeNull();
});

it.each([USER, "other"])("keeps credential guidance without inferring repository failures from prose (owner %s)", async (owner) => {
  folder({ owner });
  const summary = "No saved key or sign-in can be used for its CLI. Add one or renew it.";
  const made = app({ body: roundDoc({ status: "plan_failed", texts: [], failure: { code: "sign_in", summary } }) });
  renderPlan();
  expect(await screen.findByText(summary)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "Credentials settings" })).toHaveAttribute("href", "/settings?section=credentials");

  const uncoded = "The linked repository can't be reached.";
  made.read = { body: roundDoc({ status: "plan_failed", texts: [], failure: { summary: uncoded } }) };
  await notice(made);
  expect(await screen.findByText(uncoded)).toBeInTheDocument();
  expect(screen.queryByRole("link", { name: "Settings → Repositories" })).toBeNull();
  expect(screen.queryByRole("link", { name: "Credentials settings" })).toBeNull();
});

// Break: Escape wiping words, or leaving an empty box open with focus lost.
it("closes only an empty box on Escape, and gives focus back to its button", async () => {
  const user = userEvent.setup();
  const made = app();
  renderPlan();
  const typing = await openBox(user, "R1");
  expect(screen.queryByRole("button", { name: "Comment on R1" })).toBeNull();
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

it.each([USER, "other"])("heads a master's plan with its group and links each plan it drew from (owner %s)", async (owner) => {
  folder({ owner });
  const body = roundDoc(owner === USER ? {} : { actions: [] });
  Object.assign(body.rounds[0], {
    kind: "master", lane: null, run: null, group: 2,
    sources: [{ lane: "web", run: "f-web", run_name: "nightly", round: "web-1" }, { lane: null, run: null, round: "m1" }],
  });
  app({ body: { ...body, ...LOCATION, round_repository: { ...ORIGINAL, folder: "" } } });
  renderPlan();
  expect(await screen.findByRole("heading", { name: "Master plan of group 2" })).toBeInTheDocument();
  expect(screen.getByText("acme/original@1234abc")).toBeVisible();
  await userEvent.click(screen.getByText("Round details & index"));
  expect(screen.getByText("acme/original")).toBeVisible();
  expect(screen.getByText("1234abc")).toBeVisible();
  expect(screen.queryByText("Folder")).toBeNull();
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

/** Mount the plan page with the optional Refinements source flag. */
function renderPlanFrom(fromRefinements: boolean) {
  const { Wrapper } = liveWrapper();
  return render(<PlanPageView workflowId={WF} roundId={ROUND} fromRefinements={fromRefinements} />, { wrapper: Wrapper });
}

// Break: the return link omitted on loading, failed or missing plans, or shown without the marker.
it.each([
  ["loading", () => new Promise<Response>(() => {}), "Loading plan…"],
  ["unavailable", () => Promise.resolve(new Response(JSON.stringify({ detail: "down" }), { status: 503 })), "Refinement is unavailable. Try again later."],
  ["absent", () => Promise.resolve(new Response(JSON.stringify({ detail: "missing" }), { status: 404 })), "This plan was not found."],
])("shows Back to the list beside the workflow link when an authorized plan is %s", async (_state, answer, text) => {
  const fetched = vi.fn((input: RequestInfo | URL) => {
    void input;
    return answer();
  });
  vi.stubGlobal("fetch", fetched);
  renderPlanFrom(true);
  expect(await screen.findByText(text)).toBeVisible();
  expect(screen.getByRole("link", { name: "Back to the list" })).toHaveAttribute("href", "/tasks?section=refinements");
  expect(screen.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(fetched.mock.calls.map(([input]) => new URL(String(input), "http://localhost").pathname)).toEqual([
    "/api/ge/analyses/launch-options",
    `/api/ge/refinement/workflows/${WF}/rounds/${ROUND}`,
  ]);
});

it.each([USER, "other"])("shows Back to the list only with the Refinements marker for owner %s and preserves saved location", async (owner) => {
  folder({ owner });
  const made = app({ body: { ...roundDoc(owner === USER ? {} : { actions: [] }), ...LOCATION } });
  const first = renderPlanFrom(true);
  expect(await screen.findByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(screen.getByRole("link", { name: "Back to the list" })).toHaveAttribute("href", "/tasks?section=refinements");
  expect(screen.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(made.reads).toBe(1);
  first.unmount();

  renderPlanFrom(false);
  expect(await screen.findByText("acme/original/evals/shop@1234abc")).toBeVisible();
  expect(screen.queryByRole("link", { name: "Back to the list" })).toBeNull();
  expect(screen.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
});

it.each([401, 403, 404])("hides Back to the list when the workflow read is refused with %i", async (status) => {
  vi.spyOn(tracesApi, "fetchTraceFolder").mockRejectedValue(new DatasetRequestError("Denied", status));
  const made = app();
  renderPlanFrom(true);
  expect(await screen.findByText(/This workflow was not found|don't have access/)).toBeVisible();
  expect(screen.queryByRole("link", { name: "Back to the list" })).toBeNull();
  expect(made.reads).toBe(0);
});

it("hides Back to the list when refinement is not configured on the workflow", async () => {
  folder({ setUp: false });
  const made = app();
  renderPlanFrom(true);
  expect(await screen.findByText("This page was not found.")).toBeVisible();
  expect(screen.queryByRole("link", { name: "Back to the list" })).toBeNull();
  expect(made.reads).toBe(0);
});

it("renders WorkflowCrumbs with the lane link on a lane plan and omits it on a master plan", async () => {
  folder();
  app({ body: roundDoc() });
  const first = renderPlanFrom(false);
  expect(await screen.findByText("Text of R2.")).toBeVisible();
  const crumbs = within(screen.getByRole("navigation", { name: "Where you are" }));
  expect(crumbs.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(crumbs.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(crumbs.getByRole("link", { name: "web" })).toHaveAttribute("href", `/tasks/workflows/${WF}/lanes/web`);
  first.unmount();

  const baseMaster = roundDoc();
  const master = {
    ...baseMaster,
    rounds: [{ ...baseMaster.rounds[0], kind: "master", lane: null, run: null, group: 2 }],
  };
  app({ body: master });
  renderPlanFrom(false);
  expect(await screen.findByRole("heading", { name: "Master plan of group 2" })).toBeVisible();
  const masterCrumbs = within(screen.getByRole("navigation", { name: "Where you are" }));
  expect(masterCrumbs.getByRole("link", { name: "Workflows" })).toHaveAttribute("href", "/tasks?section=workflows");
  expect(masterCrumbs.getByRole("link", { name: "shop" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(masterCrumbs.queryByRole("link", { name: "web" })).toBeNull();
});

it("shows unconfirmed PR wording on an approved round plan awaiting a pull request result", async () => {
  const body = roundDoc({
    status: "pr_opening",
    approved: 1,
    actions: [commentAction(false)],
    stages: [
      { label: "plan", position: 1, status: "done", started_at: AT, ended_at: AT },
      { label: "build", position: 2, status: "done", started_at: AT, ended_at: AT },
      { label: "pull_request", position: 3, status: "running", started_at: null, ended_at: null },
    ],
  });
  body.plans[0].versions[0].source = "approved";
  app({ body });
  renderPlan();
  expect(await screen.findByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(screen.getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(document.body).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

it("updates Batch launch details on the round notice and clears them after planning", async () => {
  const doc = roundDoc({ status: "planning", texts: [] });
  const made = app({ body: { ...doc, rounds: [{ ...doc.rounds[0], launch_phase: "SCHEDULED" }] } });
  renderPlan();
  await screen.findByText("Planning");
  expect(screen.getByText("Batch · Scheduled")).toBeVisible();
  made.read = { body: { ...doc, rounds: [{ ...doc.rounds[0], launch_phase: "RUNNING", pid: 42 }] } };
  await notice(made);
  expect(await screen.findByText("Batch · Running · PID 42")).toBeVisible();
  made.read = { body: roundDoc() };
  await notice(made);
  await screen.findByText("Plan ready for review");
  expect(screen.queryByText(/Batch ·/)).toBeNull();
});
