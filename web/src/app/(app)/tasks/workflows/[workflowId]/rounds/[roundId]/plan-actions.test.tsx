import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as tracesApi from "@/data/traces-client";
import * as identityStore from "@/lib/identity-store";
import { FakeSource, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { PlanPageView } from "./plan-page";

const { push } = vi.hoisted(() => ({ push: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const ROUND = "shop-web-1";
const NOTICE = `refinement:${WF}:${ROUND}`;
const PLAN = "# Plan\n## Findings\n### R1 Retry the failed call\nText of R1.";

/** A button of a record: on, or off with the service's reason. */
function button(id: string, label: string, why: string | null = null) {
  return { id, label, enabled: why === null, why_not: why, input: [] };
}

/** What the owner of a plan waiting for review is offered. */
function offered({ revise = null as string | null } = {}) {
  return [
    button("approve", "Approve and build"),
    button("revise", "Send comments", revise),
    button("edit", "Edit the text"),
    button("comment", "Comment"),
  ];
}

interface Shape {
  texts?: readonly string[];
  actions?: unknown[];
  round?: unknown[];
  approved?: number | null;
  failure?: { code: string; summary: string } | null;
  drafts?: number;
}

/** A round's three steps as the service writes them, none begun past the plan. */
const STAGES = ["plan", "build", "pull_request"].map((label, position) => (
  { label, position, status: position === 0 ? "done" : "waiting", started_at: null, ended_at: null }
));

/** One round's document in the service's record format. */
function roundDoc({ texts = [PLAN], actions = offered(), round = [], approved = null, failure = null, drafts = 0 }: Shape = {}) {
  const ids = Array.from({ length: drafts }, (_, at) => `C${at + 1}`);
  return {
    format: 1,
    rounds: [{ id: ROUND, workflow: WF, kind: "lane", group: null, sources: [], lane: "web", run: "run-0412", status: failure ? "build_failed" : "plan_ready", stages: STAGES, failure, actions: round }],
    plans: [{ round: ROUND, versions: texts.map((_, at) => ({ version: at + 1, source: "draft", at: null, withheld: null })), approved, problem: null, actions }],
    plan_texts: texts.map((text, at) => ({ round: ROUND, version: at + 1, text, points: [{ item: "R1", line: 2 }] })),
    comments: ids.map((id) => ({ round: ROUND, id, state: "draft", withheld: null })),
    comment_texts: ids.map((id) => ({ round: ROUND, id, item: "R1", text: "Why this one?", answer: null })),
  };
}

/** Stand in for the app's round routes; each press is noted and answered by `onPress`. */
function app(first: Shape = {}) {
  const made = {
    read: roundDoc(first),
    reads: 0,
    presses: [] as { to: string; body: unknown }[],
    onPress: (to: string): Response | Promise<Response> => new Response(JSON.stringify({ to })),
  };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const to = new URL(String(input), "http://localhost").pathname.split(`/rounds/${ROUND}`)[1] ?? "";
    if ((init?.method ?? "GET") === "GET") {
      made.reads += 1;
      return new Response(JSON.stringify(made.read));
    }
    made.presses.push({ to, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    // The comment route answers with the round itself, which the page keeps.
    const answer = await made.onPress(to);
    return to === "/comments" && answer.ok ? new Response(JSON.stringify(made.read)) : answer;
  }));
  return made;
}

/** An answer the test gives when it chooses to. */
function held() {
  let give!: (answer: Response) => void;
  const answer = new Promise<Response>((resolve) => { give = resolve; });
  return { answer, give: (status = 200) => give(new Response("{}", { status })) };
}

/** Mount the page inside a live stream of its own. */
function open() {
  const { Wrapper } = liveWrapper();
  return render(<PlanPageView workflowId={WF} roundId={ROUND} />, { wrapper: Wrapper });
}

/** Tell every open page that the round changed, and wait until it was read again. */
async function notice(made: ReturnType<typeof app>) {
  await waitFor(() => expect(streamSubjects()).toContain(NOTICE));
  const before = made.reads;
  act(() => FakeSource.instances.filter((source) => !source.closed).forEach((source) => source.changed([NOTICE])));
  await waitFor(() => expect(made.reads).toBeGreaterThan(before));
}

const named = (name: string) => screen.getByRole<HTMLButtonElement>("button", { name });
const editor = () => screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Plan text" });

/** Open the editor and type *words* at the end of the plan. */
async function type(user: ReturnType<typeof userEvent.setup>, words: string) {
  await user.click(await screen.findByRole("button", { name: "Edit the text" }));
  await user.type(editor(), words);
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({
    folder_id: WF, owner_id: USER, name: "shop", created_at: "2026-12-23T10:00:00Z", groups: [], refinement: { repository: null },
  });
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  push.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

// Break: the editor fed from the read, so a new version replaces what is half typed or is saved over.
it("keeps an edit when a newer version arrives, and saves and approves nothing over it", async () => {
  const user = userEvent.setup();
  const made = app();
  open();
  await type(user, " Mine.");
  const box = editor();

  made.read = roundDoc({ texts: [PLAN, `${PLAN} Theirs.`] });
  await notice(made);

  expect(await screen.findByText(/Version 2 is newer than the version 1 you're editing/)).toBeInTheDocument();
  expect(editor()).toBe(box);
  expect(box.value).toBe(`${PLAN} Mine.`);
  expect(named("Save plan")).toBeDisabled();
  expect(named("Approve my edit and build")).toBeDisabled();
  await user.click(named("Show what version 2 changed"));
  expect(screen.getByRole("combobox", { name: "Compare with" })).toHaveValue("1");
  expect(named("Edit the text (not saved)")).toBeEnabled();
  expect(made.presses).toEqual([]);
});

// Break: an unsaved edit lost on a reload, or thrown away without asking.
it("gives an unsaved edit back when the page is opened again, and discards it only on a yes", async () => {
  const user = userEvent.setup();
  app();
  const first = open();
  await type(user, " Mine.");
  first.unmount();

  open();
  expect(await screen.findByRole("textbox", { name: "Plan text" })).toHaveValue(`${PLAN} Mine.`);
  const confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  await user.click(named("Discard my edit"));
  expect(editor().value).toBe(`${PLAN} Mine.`);
  confirm.mockReturnValue(true);
  await user.click(named("Discard my edit"));
  expect(editor().value).toBe(PLAN);
});

// Break: a refused save's words left beside the saved text once that edit is thrown away.
it("takes a refused save's words away with the edit", async () => {
  const user = userEvent.setup();
  const made = app();
  made.onPress = () => new Response(JSON.stringify({ detail: "the plan is empty" }), { status: 422 });
  open();
  await user.click(await screen.findByRole("button", { name: "Edit the text" }));
  await user.clear(editor());
  await user.click(named("Save plan"));
  expect(await screen.findByRole("alert")).toHaveTextContent("The plan is empty");

  vi.spyOn(window, "confirm").mockReturnValue(true);
  await user.click(named("Discard my edit"));

  expect(editor().value).toBe(PLAN);
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

// Break: one tab letting go of its edit and taking with it the words another tab typed since.
it("leaves another tab's later words when this tab discards its edit", async () => {
  const user = userEvent.setup();
  app();
  const first = within(open().container);
  await user.click(await first.findByRole("button", { name: "Edit the text" }));
  await user.type(first.getByRole("textbox", { name: "Plan text" }), " Mine.");
  const second = within(open().container);
  await user.type(await second.findByRole("textbox", { name: "Plan text" }), " Later.");

  vi.spyOn(window, "confirm").mockReturnValue(true);
  await user.click(first.getByRole("button", { name: "Discard my edit" }));
  cleanup();
  open();

  expect(await screen.findByRole("textbox", { name: "Plan text" })).toHaveValue(`${PLAN} Mine. Later.`);
});

// Break: a late yes to Save clearing what was typed after the press.
it("keeps what was typed after Save was pressed, on the version the save made", async () => {
  const user = userEvent.setup();
  const made = app();
  const save = held();
  made.onPress = () => save.answer;
  open();
  await type(user, " One.");
  await user.click(named("Save plan"));
  await user.type(editor(), " Two.");

  made.read = roundDoc({ texts: [PLAN, `${PLAN} One.`] });
  save.give();

  expect(await screen.findByText("Editing version 2")).toBeInTheDocument();
  expect(editor().value).toBe(`${PLAN} One. Two.`);
  await waitFor(() => expect(named("Save plan")).toBeEnabled());
  expect(made.presses).toEqual([{ to: "/plan", body: { version: 1, plan: `${PLAN} One.` } }]);
});

/** A comment typed on R1 in an earlier visit and never saved. */
function typedBefore() {
  window.localStorage.setItem(`ge.plan-comment.v1:${USER}:${ROUND}:R1`, JSON.stringify({ text: "And this?", base: "" }));
}

// Break: the revision asked for while a box is still unsaved, so the planner never reads it.
it("saves every comment box before it sends the comments", async () => {
  const user = userEvent.setup();
  typedBefore();
  const made = app();
  const save = held();
  made.onPress = (to) => (to === "/comments" ? save.answer : new Response("{}"));
  open();

  await user.click(await screen.findByRole("button", { name: "Send comments" }));
  expect(made.presses).toEqual([{ to: "/comments", body: { item: "R1", text: "And this?" } }]);
  save.give();

  await waitFor(() => expect(made.presses.map((press) => press.to)).toEqual(["/comments", "/revise"]));
});

// Break: the save that a press makes taking away the words typed after the press.
it("sends the words as they were at the press, and keeps what is typed since unsaved", async () => {
  const user = userEvent.setup();
  typedBefore();
  const made = app();
  const save = held();
  made.onPress = (to) => (to === "/comments" ? save.answer : new Response("{}"));
  open();

  await user.click(await screen.findByRole("button", { name: "Send comments" }));
  const box = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Your comment on R1" });
  await user.type(box, " More.");
  made.read = roundDoc({ drafts: 1 });
  (made.read.comment_texts[0] as { text: string }).text = "And this?";
  save.give();

  await waitFor(() => expect(made.presses.map((press) => press.to)).toEqual(["/comments", "/revise"]));
  expect(made.presses[0].body).toEqual({ item: "R1", text: "And this?" });
  await waitFor(() => expect(named("Send comments")).toBeInTheDocument());
  expect(box.value).toBe("And this? More.");
  expect(screen.getByText("Not saved yet")).toBeInTheDocument();
  expect(JSON.parse(window.localStorage.getItem(`ge.plan-comment.v1:${USER}:${ROUND}:R1`) ?? "null")).toEqual({
    text: "And this? More.",
    base: "And this?",
  });
});

// Break: a first comment that is only typed, and the button that would save and send it kept off.
it("offers Send comments for a first comment that is only typed", async () => {
  typedBefore();
  app({ actions: offered({ revise: "There are no comments to send" }) });
  open();

  expect(await screen.findByRole("button", { name: "Send comments" })).toBeEnabled();
  expect(screen.getByRole("button", { name: "Send comments" })).not.toHaveAttribute("title");
  expect(screen.queryByText("There are no comments to send")).not.toBeInTheDocument();
});

// Break: a revision started over a comment that could not be saved.
it("sends nothing to the planner when a comment can't be saved", async () => {
  const user = userEvent.setup();
  typedBefore();
  const made = app();
  made.onPress = () => new Response(JSON.stringify({ detail: "Refinement is unavailable. Try again later." }), { status: 503 });
  open();

  await user.click(await screen.findByRole("button", { name: "Send comments" }));

  expect(await screen.findByText(/No answer came back/)).toBeInTheDocument();
  expect(made.presses.map((press) => press.to)).toEqual(["/comments"]);
});

// Break: a refused copy that says nothing, so that Discard beside it loses the text.
it("says when a copy of an edit that can't be saved is refused", async () => {
  const user = userEvent.setup();
  const made = app();
  open();
  await type(user, " Mine.");
  vi.spyOn(navigator.clipboard, "writeText").mockRejectedValue(new DOMException("denied", "NotAllowedError"));
  made.read = roundDoc({ approved: 1 });
  await notice(made);

  await user.click(await screen.findByRole("button", { name: "Copy" }));

  expect(await screen.findByRole("button", { name: "Copy failed" })).toBeInTheDocument();
  expect(editor()).toHaveValue(`${PLAN} Mine.`);
});

// Break: one page's approval taking the other page's unsaved words with it.
it("keeps what a second page typed when the first one approves", async () => {
  const user = userEvent.setup();
  const made = app();
  const first = within(open().container);
  await first.findByRole("button", { name: "Approve and build" });
  const second = within(open().container);
  await user.click(await second.findByRole("button", { name: "Edit the text" }));
  await user.type(second.getByRole("textbox", { name: "Plan text" }), " Mine.");

  await user.click(first.getByRole("button", { name: "Approve and build" }));
  made.read = roundDoc({ texts: [PLAN, PLAN], approved: 2 });
  await notice(made);

  expect(await second.findByText("This plan was approved, so your edit can't be saved.")).toBeInTheDocument();
  expect(second.getByRole("textbox", { name: "Plan text" })).toHaveValue(`${PLAN} Mine.`);
  expect(second.getByRole("textbox", { name: "Plan text" })).toHaveAttribute("readonly");
  expect(second.getByRole("button", { name: "Copy" })).toBeInTheDocument();
  expect(made.presses).toEqual([{ to: "/approve", body: { version: 1 } }]);
  // Seen as closed, the text is no longer kept in the browser.
  expect(Object.keys(window.localStorage).filter((key) => key.startsWith("ge.plan-edit."))).toEqual([]);
});

// Break: a plan approved over a comment that was saved or typed and never sent.
it("leaves Approve off while a comment is not sent", async () => {
  const user = userEvent.setup();
  typedBefore();
  const made = app({ drafts: 1 });
  open();

  const approve = await screen.findByRole("button", { name: "Approve and build" });
  expect(approve).toBeDisabled();
  expect(approve).toHaveAccessibleDescription(/Send or clear your 1 unsent comment before you approve\./);
  await user.click(approve);
  expect(made.presses.filter((press) => press.to === "/approve")).toEqual([]);
});

// Break: the edit dropped from the approval, or saved by a step of its own first.
it("sends an unsaved edit with the approval", async () => {
  const user = userEvent.setup();
  const made = app();
  open();
  await type(user, " Mine.");

  await user.click(named("Approve my edit and build"));

  expect(made.presses).toEqual([{ to: "/approve", body: { version: 1, plan: `${PLAN} Mine.` } }]);
});

// Break: a grouped lane's plan offered a build of its own, or the reader left on the plan after sending it.
it("sends a grouped lane's plan to its master and goes to the workflow", async () => {
  const user = userEvent.setup();
  const made = app({ round: [button("send_to_master", "Send to the master")] });
  open();

  await user.click(await screen.findByRole("button", { name: "Send to the master" }));

  expect(screen.queryByRole("button", { name: /Approve/ })).not.toBeInTheDocument();
  await waitFor(() => expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}`));
  expect(made.presses).toEqual([{ to: "/send", body: {} }]);
});

// Break: a press with no answer sent again, or the page left on what it showed before.
it("reads again and sends nothing again when a press gets no answer", async () => {
  const user = userEvent.setup();
  const made = app();
  made.onPress = () => Promise.reject(new TypeError("Failed to fetch"));
  open();
  const revise = await screen.findByRole("button", { name: "Send comments" });
  const before = made.reads;

  await user.click(revise);

  expect(await screen.findByRole("alert")).toHaveTextContent("No answer came back, so this may already be under way.");
  expect(made.reads).toBeGreaterThan(before);
  expect(made.presses).toHaveLength(1);
});

// Break: a second click asking for a second machine.
it("sends one approval however often the button is pressed", async () => {
  const user = userEvent.setup();
  const made = app();
  made.onPress = () => held().answer;
  open();

  const approve = await screen.findByRole("button", { name: "Approve and build" });
  await user.click(approve);
  await user.click(approve);
  await user.click(named("Send comments"));

  expect(made.presses).toHaveLength(1);
});

// Break: an approved plan read as being built when no build could start, or sent to the wrong place to mend it.
it.each([
  ["sign_in", "/settings?section=credentials"],
  ["repository", "/settings?section=repositories"],
  ["balance", null],
])("says why an approved plan is not being built, with what mends %s", async (code, href) => {
  app({ approved: 1, failure: { code, summary: "The build could not start." } });
  open();

  const said = await screen.findByText("The build could not start.");
  expect(within(said).queryByRole("link")?.getAttribute("href") ?? null).toBe(href);
});

it("keeps version controls, Saved Markdown, and actions in one sticky bar with accessible whyNot reasons", async () => {
  app({
    actions: [
      button("approve", "Approve and build"),
      button("revise", "Send comments", "There are no comments to send"),
      button("edit", "Edit the text", "A revision is running."),
      button("comment", "Comment"),
    ],
  });
  open();

  const bar = await screen.findByRole("region", { name: "Review bar" });
  expect(bar).toHaveClass("sticky", "top-0");
  const version = within(bar).getByText(/Version 1 of 1/);
  expect(version).toBeVisible();
  expect(within(version).getByText("Not approved")).toBeVisible();
  expect(within(bar).getByRole("button", { name: /^Saved Markdown · 1\.md/ })).toBeVisible();
  const revise = within(bar).getByRole("button", { name: "Send comments" });
  expect(revise).toBeDisabled();
  expect(revise).toHaveAttribute("title", "There are no comments to send");
  expect(within(bar).getByText("There are no comments to send")).toBeVisible();
  expect(within(bar).getByText("There are no comments to send")).toHaveClass("text-warn");
  expect(revise).toHaveAccessibleDescription(/There are no comments to send/);
  const edit = within(bar).getByRole("button", { name: "Edit the text" });
  expect(edit).toBeDisabled();
  expect(edit).toHaveAttribute("title", "A revision is running.");
  expect(within(bar).getByText("A revision is running.")).toBeVisible();
  expect(edit).toHaveAccessibleDescription(/A revision is running\./);
  expect(within(bar).getByRole("button", { name: "Approve and build" })).toBeEnabled();
});

it("keeps actionable unsaved-edit blocker inline when Send comments is disabled", async () => {
  const user = userEvent.setup();
  app({ actions: offered() });
  open();

  await type(user, " Edit.");
  const bar = screen.getByRole("region", { name: "Review bar" });
  const revise = within(bar).getByRole("button", { name: "Send comments" });
  expect(revise).toBeDisabled();
  expect(within(bar).getByText("Save or discard your edit before you send comments.")).toBeVisible();
  expect(within(bar).getByText("Save or discard your edit before you send comments.")).toHaveClass("text-warn");
  expect(revise).toHaveAccessibleDescription(/Save or discard your edit before you send comments\./);
});
