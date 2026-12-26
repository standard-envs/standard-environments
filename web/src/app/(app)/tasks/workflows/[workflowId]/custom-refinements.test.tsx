import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as analysesApi from "@/data/analyses-client";
import * as identityStore from "@/lib/identity-store";
import { installFakeEventSource, liveWrapper } from "@/lib/live-events.test-support";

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
function listed(rows: ReturnType<typeof record>[], { rounds = [] as object[], earlier = 0 } = {}) {
  const texts = rows.map(({ id }) => ({ id, goal: "", wrong: `Asked in ${id}\nsecond line`, notes: "" }));
  return { format: 1, refinements: rows, refinement_texts: texts, rounds, pull_requests: [], earlier };
}

/** Serve *documents* by address, and keep what was asked and sent. */
function service(documents: Record<string, object>) {
  const made = { asked: [] as string[], sent: [] as unknown[] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input).replace(/^.*?(\/refinement\/)/, "$1");
    if (init?.method === "POST") made.sent.push(JSON.parse(String(init.body)));
    else made.asked.push(path);
    return new Response(JSON.stringify(documents[init?.method === "POST" ? PATH : path]));
  }));
  return made;
}

/** Mount the owner's card. */
function renderCard() {
  const { Wrapper } = liveWrapper();
  const refinement = { repository: REPOSITORY, lane_repositories: new Map([["mac", REPOSITORY]]) };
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
  renderCard();

  const mac = (await screen.findByText("Asked in mac")).closest("li")!;
  const linux = (await screen.findByText("Asked in linux")).closest("li")!;
  expect(within(mac).getByText(waiting.summary)).toBeVisible();
  expect(within(linux).getByText("No repository is linked.")).toBeVisible();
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
