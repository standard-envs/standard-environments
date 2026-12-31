import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { CustomRefinements } from "./custom-refinements";
import { keepDraft, restoreDraft, untouched } from "./refine/refine-draft";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";
const PATH = `/refinement/workflows/${WF}/refinements`;
const REPOSITORY = { full_name: "acme/mac", folder: "", source_id: "s1", linked_at: "2026-12-23T10:00:00Z" };

/** One refinement as the service records it. */
function record(id: string, over: Record<string, unknown> = {}) {
  return {
    id, workflow: WF, lane: "mac", run: "f-nightly", run_name: "nightly", requested_at: "2026-12-23T10:00:00Z",
    status: "not_started", waiting: null, round: null, actions: [], ...over,
  };
}

/** The list's document: *rows*, each with what was typed for it. */
function listed(rows: ReturnType<typeof record>[], { rounds = [] as object[], pull_requests = [] as object[], earlier = 0 } = {}) {
  const texts = rows.map(({ id }) => ({ id, goal: "", wrong: `Asked in ${id}\nsecond line`, notes: "" }));
  return { format: 1, refinements: rows, refinement_texts: texts, rounds, pull_requests, earlier };
}

type Reply = Response | Error | DOMException;

/** Serve *documents* by address, replay optional POST replies, and keep what was asked and sent. */
function service(documents: Record<string, object>, posts: Reply[] = []) {
  const made = { asked: [] as string[], sent: [] as unknown[] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (init?.method === "POST") {
      made.sent.push(JSON.parse(String(init.body)));
      if (posts.length > 0) {
        const next = posts.shift()!;
        if (next instanceof Error || next instanceof DOMException) throw next;
        return next;
      }
    } else {
      made.asked.push(path);
    }
    return new Response(JSON.stringify(documents[init?.method === "POST" ? PATH : path]));
  }));
  return made;
}

it.each([true, false])("keeps custom logs private and selects the request on click (owner %s)", async (owned) => {
  const id = "c1000000-0000-4000-8000-000000000002";
  const url = `/refinement/workflows/${WF}/refinement-logs?request_id=${id}`;
  const made = service({
    [PATH]: listed([record(id)]),
    [url]: { format: 1, refinement_logs: { progress: [], activity: [{ phase: "plan", text: "Stopped safely" }] } },
  });
  const { Wrapper } = liveWrapper();
  render(<CustomRefinements workflowId={WF} userId={USER} owned={owned} refinement={{ repository: REPOSITORY }} />, { wrapper: Wrapper });
  await screen.findByText(`Asked in ${id}`);
  expect(made.asked).toEqual([PATH]);
  if (!owned) {
    expect(screen.queryByText("Logs")).toBeNull();
    return;
  }
  await userEvent.click(screen.getByRole("button", { name: "Logs" }));
  expect(await screen.findByText("Stopped safely")).toBeVisible();
  expect(made.asked).toEqual([PATH, url]);
});

/** Mount the owner's card. */
function renderCard(refinement: {
  repository: typeof REPOSITORY | null;
  lane_repositories: Map<string, typeof REPOSITORY>;
} = { repository: REPOSITORY, lane_repositories: new Map([["mac", REPOSITORY]]) }) {
  const { Wrapper } = liveWrapper();
  return render(<CustomRefinements workflowId={WF} userId={USER} owned refinement={refinement} />, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(analysesApi, "fetchAnalysisLaunchOptions").mockResolvedValue({ plugin: "", version: "", targets: [], refusal: null });
  push.mockClear();
});

afterEach(() => {
  cleanup();
  window.sessionStorage.clear();
  vi.unstubAllGlobals();
});

it("says why a request has no round, and Try again sends it under its own id", async () => {
  const waiting = { code: "plan_at_work", summary: "Another plan is being made from this run." };
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const made = service({ [PATH]: listed([record("a1", { waiting, actions: [tryAgain] })]) });
  renderCard();

  expect(await screen.findByText("Not started yet")).toBeInTheDocument();
  expect(screen.getByText(waiting.summary)).toBeInTheDocument();
  expect(screen.getByText("Asked in a1")).toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(made.sent).toEqual([{ id: "a1", lane: "mac", run: "f-nightly", goal: "", wrong: "Asked in a1\nsecond line", notes: "" }]);
});

it("uses each custom request's lane for a repository reason", async () => {
  const waiting = { code: "repository", summary: "The linked repository can't be reached." };
  service({ [PATH]: listed([record("mac", { waiting }), record("linux", { lane: "linux", waiting })]) });
  renderCard({ repository: null, lane_repositories: new Map([["mac", REPOSITORY]]) });

  const mac = (await screen.findByText("Asked in mac")).closest("li")!;
  const linux = (await screen.findByText("Asked in linux")).closest("li")!;
  expect(within(mac).getByText(waiting.summary)).toBeVisible();
  expect(within(linux).getByText("No repository is linked.")).toBeVisible();
});

it("shows a distinct repository refusal with its attempt and a Target link", async () => {
  const when = new Date(Date.now() - 3_600_000).toISOString();
  const waiting = { code: "disconnected", summary: "The linked repository was disconnected. Link it again, then retry.", last_attempt: when };
  service({ [PATH]: listed([record("mac", { waiting })]) });
  renderCard();

  const row = (await screen.findByText("Asked in mac")).closest("li")!;
  expect(within(row).getByText(waiting.summary)).toBeVisible();
  expect(within(row).getByText("1h ago")).toBeVisible();
  expect(within(row).getByRole("link", { name: "Target" })).toHaveAttribute("href", `/tasks/workflows/${WF}/settings?lane=mac`);
});

it("reads the earlier ones only once opened, from before the newest", async () => {
  const made = service({
    [PATH]: listed([record("new")], { earlier: 1 }),
    [`${PATH}?before=new`]: listed([record("old")]),
  });
  renderCard();

  const open = await screen.findByRole("button", { name: "1 earlier refinement" });
  expect(made.asked).toEqual([PATH]);
  await userEvent.click(open);
  expect(await screen.findByText("Asked in old")).toBeInTheDocument();
  expect(made.asked).toEqual([PATH, `${PATH}?before=new`]);
});

it("fills the form from a failed plan's row, under an id of its own", async () => {
  const rounds = [{ id: "r1", status: "plan_failed" }];
  service({ [PATH]: listed([record("a1", { status: "started", round: "r1" })], { rounds }) });
  renderCard();

  await userEvent.click(await screen.findByRole("button", { name: "Start again" }));
  expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}/refine`);
  const draft = restoreDraft(USER, WF);
  expect(draft).toMatchObject({ run: { lane: "mac", folder: "f-nightly", name: "nightly" }, wrong: "Asked in a1\nsecond line" });
  expect(draft.id).not.toBe("a1");
});

it("asks before Start again replaces text typed in the form", async () => {
  const rounds = [{ id: "r1", status: "plan_failed" }];
  service({ [PATH]: listed([record("a1", { status: "started", round: "r1" })], { rounds }) });
  keepDraft(USER, WF, { ...untouched(), wrong: "Half written" });
  const confirm = vi.fn(() => false);
  vi.stubGlobal("confirm", confirm);
  renderCard();
  const again = await screen.findByRole("button", { name: "Start again" });

  await userEvent.click(again);
  expect(restoreDraft(USER, WF).wrong).toBe("Half written");
  expect(push).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  await userEvent.click(again);
  expect(restoreDraft(USER, WF).wrong).toBe("Asked in a1\nsecond line");
  expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}/refine`);
});

it("offers Start again after Try again hits HTTP 409, keeps normal retries on row id, and asks before replacing text", async () => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const made = service({ [PATH]: listed([record("a1", { actions: [tryAgain] })]) }, [
    new TypeError("network down"),
    Response.json({ detail: "conflit-depot-42" }, { status: 409 }),
    Response.json({ detail: "conflit-depot-42" }, { status: 409 }),
  ]);
  keepDraft(USER, WF, { ...untouched(), id: "inherited-id", wrong: "Unsaved edit" });
  const confirm = vi.fn(() => false);
  vi.stubGlobal("confirm", confirm);
  renderCard();

  const retry = await screen.findByRole("button", { name: "Try again" });
  await userEvent.click(retry);
  expect(await screen.findByRole("alert")).toHaveTextContent("No answer came back, so this may already be under way.");
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();

  await userEvent.click(retry);
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflit-depot-42");
  const again = screen.getByRole("button", { name: "Start again" });
  await userEvent.click(retry);
  expect(made.sent.map((body) => (body as { id: string }).id)).toEqual(["a1", "a1", "a1"]);

  await userEvent.click(again);
  expect(confirm).toHaveBeenCalledTimes(1);
  expect(made.sent).toHaveLength(3);
  expect(restoreDraft(USER, WF)).toMatchObject({ id: "inherited-id", wrong: "Unsaved edit" });
  expect(screen.getByRole("alert")).toHaveTextContent("Conflit-depot-42");
  expect(push).not.toHaveBeenCalled();

  confirm.mockReturnValue(true);
  await userEvent.click(again);
  expect(made.sent).toHaveLength(3);
  const fresh = restoreDraft(USER, WF);
  expect(fresh).toMatchObject({ run: { lane: "mac", folder: "f-nightly", name: "nightly" }, wrong: "Asked in a1\nsecond line" });
  expect(fresh.id).not.toBe("a1");
  expect(fresh.id).not.toBe("inherited-id");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}/refine`);
});

it.each([
  ["lost reply", new TypeError("network down"), "No answer came back, so this may already be under way."],
  ["timeout", new DOMException("Timed out", "TimeoutError"), "No answer came back, so this may already be under way."],
  ["500", Response.json({ detail: "boom" }, { status: 500 }), "No answer came back, so this may already be under way."],
  ["502", Response.json({ detail: "bad gateway" }, { status: 502 }), "No answer came back, so this may already be under way."],
  ["503", Response.json({ detail: "Refinement is unavailable. Try again later." }, { status: 503 }), "No answer came back, so this may already be under way."],
  ["422", Response.json({ detail: "invalid field" }, { status: 422 }), "Invalid field"],
  ["404", Response.json({ detail: "missing" }, { status: 404 }), "This run was not found."],
] as [string, Reply, string][])("does not offer Start again when Try again fails with %s", async (_label, reply, expected) => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const made = service({ [PATH]: listed([record("a1", { actions: [tryAgain] })]) }, [reply]);
  renderCard();

  await userEvent.click(await screen.findByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(expected);
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();
  expect(made.sent.map((body) => (body as { id: string }).id)).toEqual(["a1"]);
});

it("keeps Start again clickable when refetch disables Try again after a 409", async () => {
  const enabled = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const disabled = { ...enabled, enabled: false };
  const docs = { [PATH]: listed([record("a1", { actions: [enabled] })]) };
  const made = service(docs, [Response.json({ detail: "conflict" }, { status: 409 })]);
  const baseFetch = globalThis.fetch;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const answer = await (baseFetch as typeof fetch)(input, init);
    if (init?.method === "POST") docs[PATH] = listed([record("a1", { actions: [disabled] })]);
    return answer;
  }));
  renderCard();

  const retry = await screen.findByRole("button", { name: "Try again" });
  await userEvent.click(retry);
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflict");
  expect(retry).toBeDisabled();
  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(made.sent).toHaveLength(1);
  expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}/refine`);
});

it("distinguishes a 200 saved plan_at_work result from an HTTP 409 refusal", async () => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const waiting = { code: "plan_at_work", summary: "Another plan is being made from this run." };
  service({ [PATH]: listed([record("a1", { waiting, actions: [tryAgain] })]) }, [
    Response.json(listed([record("a1", { waiting, actions: [tryAgain] })]), { status: 200 }),
    Response.json({ detail: waiting.summary }, { status: 409 }),
  ]);
  renderCard();

  const retry = await screen.findByRole("button", { name: "Try again" });
  await userEvent.click(retry);
  expect(screen.getByText(waiting.summary)).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("button", { name: "Start again" })).toBeNull();

  await userEvent.click(retry);
  expect(await screen.findByRole("alert")).toHaveTextContent(waiting.summary);
  expect(screen.getByRole("button", { name: "Start again" })).toBeVisible();
  expect(screen.getAllByText(waiting.summary)).toHaveLength(2);
});

it("stays in place with an error instead of navigating to a stale draft when setItem fails", async () => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  keepDraft(USER, WF, { ...untouched(), id: "stale-id", wrong: "Old text" });
  service({ [PATH]: listed([record("a1", { actions: [tryAgain] })]) }, [
    Response.json({ detail: "conflict" }, { status: 409 }),
  ]);
  vi.stubGlobal("confirm", vi.fn(() => true));
  const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("quota"); });
  renderCard();

  await userEvent.click(await screen.findByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflict");
  const again = screen.getByRole("button", { name: "Start again" });
  await userEvent.click(again);

  expect(push).not.toHaveBeenCalled();
  expect(restoreDraft(USER, WF)).toMatchObject({ id: "stale-id", wrong: "Old text" });
  expect(screen.getByText("Could not save the new draft in this tab.")).toBeVisible();
  expect(screen.getByText("Conflict")).toBeVisible();

  setItem.mockRestore();
  await userEvent.click(again);
  expect(screen.queryByText("Could not save the new draft in this tab.")).toBeNull();
  expect(screen.queryByText("Conflict")).toBeNull();
  expect(restoreDraft(USER, WF).id).not.toBe("stale-id");
  expect(restoreDraft(USER, WF).id).not.toBe("a1");
  expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}/refine`);
});

it("renders one Start again button when a plan_failed row also gets a 409 from Try again and handles failed copy", async () => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const rounds = [{ id: "r1", status: "plan_failed" }];
  service({ [PATH]: listed([record("a1", { status: "started", round: "r1", actions: [tryAgain] })], { rounds }) }, [
    Response.json({ detail: "conflict" }, { status: 409 }),
  ]);
  keepDraft(USER, WF, { ...untouched(), id: "stale-id", wrong: "Old text" });
  vi.stubGlobal("confirm", vi.fn(() => true));
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("quota"); });
  renderCard();

  await userEvent.click(await screen.findByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Conflict");
  expect(screen.getAllByRole("button", { name: "Start again" })).toHaveLength(1);
  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(push).not.toHaveBeenCalled();
  expect(screen.getByText("Could not save the new draft in this tab.")).toBeVisible();
});

it("shows the service reason for an inherited link and handles a later 409", async () => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  const waiting = { code: "repository", summary: "The linked repository can't be reached." };
  const made = service({ [PATH]: listed([record("a1", { waiting, actions: [tryAgain] })]) }, [
    Response.json({ detail: "Link a repository to the workflow or this lane first." }, { status: 409 }),
  ]);
  renderCard({ repository: REPOSITORY, lane_repositories: new Map() });

  expect(await screen.findByText(waiting.summary)).toBeVisible();
  await userEvent.click(screen.getByRole("button", { name: "Try again" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Link a repository to the workflow or this lane first.");
  await userEvent.click(screen.getByRole("button", { name: "Start again" }));
  expect(made.sent).toHaveLength(1);
  const fresh = restoreDraft(USER, WF);
  expect(fresh.id).not.toBe("a1");
  expect(fresh.run).toMatchObject({ lane: "mac", folder: "f-nightly" });
  expect(push).toHaveBeenCalledWith(`/tasks/workflows/${WF}/refine`);
});

it("shows unconfirmed PR wording for pr_opening and keeps recorded PR links", async () => {
  const prUrl = "https://github.com/example-org/original-repo/pull/42";
  service({
    [PATH]: listed(
      [record("open", { status: "started", round: "r-open" }), record("done", { status: "started", round: "r-done" })],
      {
        rounds: [{ id: "r-open", status: "pr_opening" }, { id: "r-done", status: "pr_opened" }],
        pull_requests: [{ round: "r-done", url: prUrl }],
      },
    ),
  });
  renderCard({ repository: null, lane_repositories: new Map() });

  const openRow = (await screen.findByText("Asked in open")).closest("li")!;
  const doneRow = screen.getByText("Asked in done").closest("li")!;
  expect(within(openRow).getByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(openRow).not.toHaveTextContent("Opening the PR");
  expect(within(doneRow).getByText("PR opened")).toHaveClass("text-ok");
  expect(within(doneRow).getByRole("link", { name: "Pull request #42" })).toHaveAttribute("href", prUrl);
});

it("hides the Custom refinements card once loaded with no rows", async () => {
  service({ [PATH]: listed([]) });
  const { container } = renderCard();
  expect(screen.getByRole("region", { name: "Custom refinements" })).toBeVisible();
  expect(screen.getByText("Loading refinements…")).toBeVisible();
  await vi.waitFor(() => expect(screen.queryByRole("region", { name: "Custom refinements" })).toBeNull());
  expect(container).toBeEmptyDOMElement();
});

it("shows one shared MachineCost line even when multiple rows offer Try again", async () => {
  const tryAgain = { id: "try_again", label: "Try again", enabled: true, why_not: null, input: [] };
  service({ [PATH]: listed([record("a1", { actions: [tryAgain] }), record("a2", { actions: [tryAgain] })]) });
  renderCard();

  expect(await screen.findAllByRole("button", { name: "Try again" })).toHaveLength(2);
  expect(screen.getAllByText(/Starting a refinement runs on a new machine/)).toHaveLength(1);
  expect(screen.queryByRole("link", { name: "Start a refinement" })).toBeNull();
});

it("moves Batch details to the matching round on a workflow notice", async () => {
  const documents = { [PATH]: listed([record("a1", { status: "starting", launch_phase: "SCHEDULED" })]) };
  service(documents);
  renderCard();
  await screen.findByText("Starting");
  expect(screen.getByText("Batch · Scheduled")).toBeVisible();
  const subject = `refinement:${WF}`;
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  documents[PATH] = listed([
    record("a1", { status: "started", round: "r2" }), record("a2", { status: "started", round: "r1" }),
  ], { rounds: [{ id: "r1", status: "plan_ready" }, { id: "r2", status: "planning", launch_phase: "RUNNING", pid: 42 }] });
  act(() => emitChange([subject]));
  await screen.findByText("Planning");
  expect(screen.getByText("Asked in a1").closest("li")).toHaveTextContent("Batch · Running · PID 42");
  expect(screen.getByText("Asked in a2").closest("li")).not.toHaveTextContent("Batch");
  expect(screen.queryByText("Batch · Scheduled")).toBeNull();
});
