import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { documentOf, saved, workflowId } from "@/data/refinement-cards.test-support";
import * as statusApi from "@/data/refinement-status-client";
import { PRESETS, setIdentity } from "@/lib/identity-store";
import { emitChange, FakeSource, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { Refinements } from "./refinements";

const VIEWER = PRESETS.contributor;
const CARDS = `refinement_cards:${VIEWER.userId}`;
const VISIBILITY = `trace_folders:${VIEWER.userId}`;

/** A workflow as returned by the app's folder list. */
function folder(n: number, owner = VIEWER.userId) {
  return {
    folder_id: workflowId(n),
    owner_id: owner,
    name: `Workflow ${n}`,
    created_at: "2026-12-01T00:00:00+00:00",
  };
}

/** Mount the section under the app's query and live stream providers. */
function renderCards() {
  return render(<Refinements />, { wrapper: liveWrapper().Wrapper });
}

beforeEach(() => {
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  setIdentity(VIEWER);
  installFakeEventSource();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("interleaves signed batches and links to the service-selected plan before the newer failed plan", async () => {
  const read = vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json([folder(1), folder(2), folder(3), folder(4)]);
    if (path === "/api/ge/refinement/refinements") {
      return Response.json([documentOf(saved(3, true), saved(1)), documentOf(saved(4), saved(2))]);
    }
    throw new Error(`Unexpected read ${path}`);
  });
  vi.stubGlobal("fetch", read);
  renderCards();

  const list = await screen.findByRole("list", { name: "Saved refinement cards" }, { timeout: 350 });
  expect(screen.getByText("4 refinements, newest first.")).toBeVisible();
  expect(within(list).getAllByRole("heading").map((heading) => heading.textContent))
    .toEqual(["Saved card 4", "Saved card 3", "Saved card 2", "Saved card 1"]);
  const card = within(list).getByRole("article", { name: "Saved card 3" });
  expect(within(card).getByText("Goal:").closest("p")).toHaveTextContent("Goal: Goal 3");
  expect(within(card).getByText("Plan done")).not.toBeVisible();
  expect(within(card).getByText("2 plans")).toBeVisible();
  fireEvent.click(within(card).getByText("2 plans"));
  expect(within(card).getByText("Plan done")).toBeVisible();
  expect(within(within(card).getByRole("list", { name: "Selected plan" })).getByRole("link", { name: "Open selected plan" })).toHaveAttribute(
    "href", `/tasks/workflows/${folder(3).folder_id}/rounds/run-3-1?from=refinements`,
  );
  expect(within(within(card).getByRole("list", { name: "Other plans" })).getAllByRole("link").map((link) => link.getAttribute("href"))).toEqual([
    `/tasks/workflows/${folder(3).folder_id}/rounds/run-3-2?from=refinements`,
  ]);
  const single = within(list).getByRole("article", { name: "Saved card 1" });
  expect(within(single).getByText("1 plan")).toBeVisible();
  expect(within(within(single).getByRole("list", { name: "Selected plan" })).getAllByRole("link")).toHaveLength(1);
  expect(read.mock.calls.map(([path]) => path)).toEqual([
    "/api/ge/trace-folders", "/api/ge/refinement/refinements",
  ]);
});

it("keeps a tree-only card beside a work run with the same identifier and leaves absent text unknown", async () => {
  const stored = documentOf(saved(1), saved(2));
  stored.cards[1] = { ...stored.cards[1], workflow: workflowId(1), work_run: null, tree: "work-1" };
  stored.rounds[1].workflow = workflowId(1);
  stored.card_texts = [stored.card_texts[0]];
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json([folder(1)]);
    return Response.json([stored]);
  }));
  renderCards();

  const tree = await screen.findByRole("article", { name: "Session work-1" });
  expect(screen.getByText("2 refinements, newest first.")).toBeVisible();
  expect(within(tree).queryByRole("heading")).toBeNull();
  expect(within(tree).queryByText("Goal 2")).toBeNull();
  expect(within(tree).queryByText(/Goal:/u)).toBeNull();
  expect(within(tree).queryByText(/\bRun\b/u)).toBeNull();
  expect(within(tree).getByText("1 plan")).toBeVisible();
  expect(within(within(tree).getByRole("list", { name: "Selected plan" })).getByRole("link", { name: "Open selected plan" })).toHaveAttribute(
    "href", `/tasks/workflows/${workflowId(1)}/rounds/run-2-1?from=refinements`,
  );
  const owned = screen.getByRole("article", { name: "Saved card 1" });
  expect(within(owned).getByText("Goal:").closest("p")).toHaveTextContent("Goal: Goal 1");
  expect(within(owned).getByText("1 plan")).toBeVisible();
});

it("removes a revoked share during an old read and keeps it off screen after an error and retry", async () => {
  const initial = documentOf(saved(1), saved(2));
  initial.cards[0].form_saved_at = initial.cards[0].created_at!;
  initial.cards[0].agent_session = { id: "saved-owner-session", cli: "claude" };
  const pending = Promise.withResolvers<Response>();
  let share = true;
  let reads = 0;
  const fetched = vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json(share ? [folder(1), folder(2, "other")] : [folder(1)]);
    if (path !== "/api/ge/refinement/refinements") throw new Error(`Unexpected read ${path}`);
    reads++;
    if (reads === 1) return Response.json([initial]);
    if (reads === 2) return pending.promise;
    if (reads === 3) return Response.json({ detail: "Unavailable" }, { status: 503 });
    return Response.json([documentOf(saved(1))]);
  });
  vi.stubGlobal("fetch", fetched);
  renderCards();

  expect(await screen.findByRole("heading", { name: "Saved card 2" })).toBeVisible();
  expect(screen.getByText("2 refinements, newest first.")).toBeVisible();
  expect(screen.getByText(/saved-owner-session/u)).toBeVisible();
  await waitFor(() => expect(streamSubjects()).toEqual([CARDS, VISIBILITY]));
  act(() => emitChange([CARDS]));
  await waitFor(() => expect(reads).toBe(2));
  share = false;
  act(() => emitChange([VISIBILITY]));
  expect(screen.queryByText("Saved card 2")).toBeNull();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
  await act(async () => pending.resolve(Response.json([initial])));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not read refinements.");
  expect(screen.queryByText("Goal 2")).toBeNull();
  expect(screen.queryByText(/Goal:/u)).toBeNull();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
  expect(streamSubjects()).toEqual([CARDS, VISIBILITY]);
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("heading", { name: "Saved card 1" })).toBeVisible();
  expect(screen.getByText("1 refinement, newest first.")).toBeVisible();
  expect(screen.queryByText("Saved card 2")).toBeNull();
  expect(reads).toBe(4);
});

it("follows the first card of an empty workflow and the first card after another workflow becomes readable", async () => {
  let scope = [folder(1)];
  let cards = [documentOf()];
  const read = vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json(scope);
    if (path === "/api/ge/refinement/refinements") return Response.json(cards);
    throw new Error(`Unexpected read ${path}`);
  });
  vi.stubGlobal("fetch", read);
  renderCards();
  expect(await screen.findByText("No saved refinements yet.")).toBeVisible();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
  await waitFor(() => expect(streamSubjects()).toEqual([CARDS, VISIBILITY]));

  cards = [documentOf(saved(1))];
  act(() => emitChange([CARDS]));
  expect(await screen.findByRole("heading", { name: "Saved card 1" })).toBeVisible();
  expect(screen.getByText("1 refinement, newest first.")).toBeVisible();

  scope = [folder(1), folder(2, "other")];
  act(() => emitChange([VISIBILITY]));
  await waitFor(() => expect(read.mock.calls.filter(([path]) => path === "/api/ge/trace-folders")).toHaveLength(2));
  cards = [documentOf(saved(1), saved(2))];
  act(() => emitChange([CARDS]));
  expect(await screen.findByRole("heading", { name: "Saved card 2" })).toBeVisible();
  expect(screen.getByText("2 refinements, newest first.")).toBeVisible();
  expect(streamSubjects()).toEqual([CARDS, VISIBILITY]);
});

it("recovers a missed share removal when the live connection returns", async () => {
  let sharing = true;
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json(sharing ? [folder(1, "other")] : []);
    if (path === "/api/ge/refinement/refinements") return Response.json(sharing ? [documentOf(saved(1))] : []);
    throw new Error(`Unexpected read ${path}`);
  }));
  renderCards();
  const goalLabel = await screen.findByText("Goal:");
  expect(goalLabel.closest("p")).toHaveTextContent("Goal: Goal 1");
  expect(screen.getByText("1 refinement, newest first.")).toBeVisible();
  const stream = FakeSource.instances.at(-1)!;
  sharing = false;
  act(() => {
    stream.onerror?.();
    stream.emit("ready", JSON.stringify([CARDS, VISIBILITY]));
  });
  expect(screen.queryByText("Goal 1")).toBeNull();
  expect(screen.queryByText(/Goal:/u)).toBeNull();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
  expect(await screen.findByText("No workflows available.")).toBeVisible();
});

it("ignores a former viewer’s response and shows a shared card without owner fields", async () => {
  const next = PRESETS.lab;
  const previous = Promise.withResolvers<Response>();
  const current = Promise.withResolvers<Response>();
  const ownCard = documentOf(saved(1));
  ownCard.cards[0].form_saved_at = ownCard.cards[0].created_at!;
  ownCard.cards[0].agent_session = { id: "private-owner-session", cli: "claude" };
  ownCard.card_texts[0].goal = "Private draft";
  const shared = documentOf(saved(1));
  shared.card_texts[0].goal = "Shared submission";
  let switched = false;
  const read = vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json([folder(1)]);
    if (path === "/api/ge/refinement/refinements") return switched ? current.promise : previous.promise;
    throw new Error(`Unexpected read ${path}`);
  });
  vi.stubGlobal("fetch", read);
  renderCards();
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));

  switched = true;
  act(() => setIdentity(next));
  await waitFor(() => expect(read).toHaveBeenCalledTimes(4));
  await act(async () => previous.resolve(Response.json([ownCard])));
  expect(screen.queryByText("Private draft")).toBeNull();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
  await act(async () => current.resolve(Response.json([shared])));
  const sharedGoal = await screen.findByText("Goal:");
  expect(sharedGoal.closest("p")).toHaveTextContent("Goal: Shared submission");
  expect(screen.getByText("1 refinement, newest first.")).toBeVisible();
  expect(screen.queryByText(/private-owner-session/u)).toBeNull();
  expect(screen.queryByText(/Form saved/u)).toBeNull();
});

it("counts only visible cards, omits Goal on empty text, and shows no count while loading", async () => {
  const pending = Promise.withResolvers<Response>();
  const filtered = saved(2);
  const only = saved(1);
  only.card.work_run = null;
  only.text.goal = "";
  const read = vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json([folder(1)]);
    if (path === "/api/ge/refinement/refinements") return pending.promise;
    throw new Error(`Unexpected read ${path}`);
  });
  vi.stubGlobal("fetch", read);
  renderCards();

  expect(await screen.findByText("Loading refinements…")).toBeVisible();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
  await act(async () => pending.resolve(Response.json([documentOf(only, filtered)])));
  const card = await screen.findByRole("article", { name: "Saved card 1" });
  expect(screen.getByText("1 refinement, newest first.")).toBeVisible();
  expect(within(card).queryByText(/Goal:/u)).toBeNull();
  expect(within(card).queryByText(/\bRun\b/u)).toBeNull();
  expect(within(card).getByText("1 plan")).toBeVisible();
  expect(screen.queryByRole("article", { name: "Saved card 2" })).toBeNull();
  expect(read.mock.calls.map(([path]) => path)).toEqual([
    "/api/ge/trace-folders", "/api/ge/refinement/refinements",
  ]);
});

it.each([
  [403, "You don’t have access to refinements.", false],
  [404, "Could not read refinements.", true],
  [503, "Could not read refinements.", true],
])("distinguishes HTTP %s from a successful empty list", async (status, notice, retry) => {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json([folder(1)]);
    return Response.json({}, { status });
  }));
  renderCards();
  expect(await screen.findByText(notice)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Retry" }) !== null).toBe(retry);
  expect(screen.queryByText("No saved refinements yet.")).toBeNull();
  expect(screen.queryByText(/refinements?, newest first/u)).toBeNull();
});

it("shows unconfirmed PR wording for pr_opening and running pull_request on Refinements cards", async () => {
  const row = saved(1);
  row.rounds[0].status = "pr_opening";
  row.rounds[0].stages[1].status = "done";
  row.rounds[0].stages[2].status = "running";
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/ge/trace-folders") return Response.json([folder(1)]);
    return Response.json([documentOf(row)]);
  }));
  renderCards();
  const card = await screen.findByRole("article", { name: "Saved card 1" });
  expect(within(within(card).getByRole("list", { name: "Selected plan" })).getByText("PR status unconfirmed")).toHaveClass("text-accent");
  expect(within(card).getByText("Pull request status unconfirmed")).not.toBeVisible();
  fireEvent.click(within(card).getByText("1 plan"));
  expect(within(card).getByText("Pull request status unconfirmed")).toHaveClass("text-accent");
  expect(card).not.toHaveTextContent(/Opening the PR|Pull request running/);
});

it("shows the Batch worker alongside the matching plan on a refinement card", async () => {
  const doc = documentOf(saved(1), saved(2));
  Object.assign(doc.rounds[1], { status: "building", launch_phase: "RUNNING", pid: 42 });
  vi.stubGlobal("fetch", vi.fn(async (path: string) =>
    Response.json(path === "/api/ge/trace-folders" ? [folder(1), folder(2)] : [doc])));
  renderCards();
  await screen.findByText("Building");
  expect(screen.getByRole("article", { name: "Saved card 2" })).toHaveTextContent("Batch · Running · PID 42");
  expect(screen.getByRole("article", { name: "Saved card 1" })).not.toHaveTextContent("Batch");
});
