import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { refinementKeys } from "@/data/refinement-client";
import * as statusApi from "@/data/refinement-status-client";
import * as identityStore from "@/lib/identity-store";
import { loads, loadsSent, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { cancelAction, EVAL, evalRecord, stages } from "./evals/eval-records.test-support";
import { EvalsList } from "./evals-list";

const USER = identityStore.PRESETS.contributor.userId;
const NOTICE = `refinement_evals:${USER}`;
/** The app's 503 body, which the page says word for word. */
const UNAVAILABLE = "Refinement is unavailable. Try again later.";

type Answer = { status?: number; body: unknown };

/** A page of the list as the app forwards it. */
function page(evals: unknown[], next: string | null = null): Answer {
  return { body: { format: 1, evals, next } };
}

/** Stand in for the app's eval list, answering by the eval a page is asked before. */
function app(pages: Record<string, Answer>) {
  const made = { pages, asked: [] as string[] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname, searchParams } = new URL(String(input), "http://localhost");
    if (!pathname.endsWith("/refinement/evals") || (init?.method ?? "GET") !== "GET") {
      throw new Error(`unexpected fetch ${init?.method ?? "GET"} ${pathname}`);
    }
    const before = searchParams.get("before") ?? "";
    made.asked.push(before);
    const answer = made.pages[before];
    return new Response(JSON.stringify(answer.body), { status: answer.status ?? 200 });
  }));
  return made;
}

/** Mount the list inside the tab's live stream. */
function renderList() {
  const { client, Wrapper } = liveWrapper();
  render(<EvalsList userId={USER} />, { wrapper: Wrapper });
  return client;
}

/** The text of each row, in the order drawn. */
function rows() {
  return within(screen.getByRole("list", { name: "Evals" })).getAllByRole("listitem").map((item) => item.textContent);
}

beforeEach(() => {
  vi.spyOn(statusApi, "fetchRefinementStatus").mockResolvedValue({ configured: true });
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-23T12:00:00Z"));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("gives each eval a line with its kind, model, age and standing, which opens its page", async () => {
  app({
    "": page([
      evalRecord({ status: "held", actions: [] }),
      evalRecord({ id: "eval-made-up-2", label: "Refund checks", type: "single", status: "running", stages: stages() }),
    ]),
  });
  renderList();

  await screen.findByRole("list", { name: "Evals" });
  expect(rows()).toEqual([
    "Ticket triageHeld for youteam · claude · model-a · 2h ago",
    "Refund checksStartingsingle agent · claude · model-a · 2h ago",
  ]);
  expect(screen.getByRole("link", { name: /Ticket triage/ })).toHaveAttribute("href", `/tasks/evals/${EVAL}`);
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("shows the source round reference when present and handles legacy records omitting CLI and round", async () => {
  app({
    "": page([
      evalRecord({ id: "eval-with-round", label: "With round", round: "run-round-7", builder: { cli: "codex", model: "model-b", effort: "high" } }),
      evalRecord({ id: "eval-legacy", label: "Legacy", round: undefined, builder: { model: "model-old", effort: "" } }),
    ]),
  });
  renderList();

  await screen.findByRole("list", { name: "Evals" });
  expect(rows()).toEqual([
    "With roundRunningteam · codex · model-b · from run-round-7 · 2h ago",
    "LegacyRunningteam · model-old · 2h ago",
  ]);
});

it("says there are no evals only when the service says there are none", async () => {
  app({ "": page([]) });
  renderList();

  expect(await screen.findByText("No evals yet.")).toBeVisible();
});

it("shows a retryable error when a configured service returns 404", async () => {
  app({ "": { status: 404, body: { detail: "Not Found" } } });
  const client = renderList();

  await waitFor(() => expect(client.getQueryState(refinementKeys.evals(USER))?.status).toBe("error"));
  expect(await screen.findByText("Could not load your evals.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
});

it("says an outage is one and reads again on Retry, never that there are no evals", async () => {
  const made = app({ "": { status: 503, body: { detail: UNAVAILABLE } } });
  renderList();

  expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
  expect(screen.queryByText("No evals yet.")).not.toBeInTheDocument();

  made.pages[""] = page([evalRecord()]);
  await userEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("link", { name: /Ticket triage/ })).toBeVisible();
  expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
});

it("adds the older evals on Show more, asked for by the last one shown", async () => {
  const made = app({
    "": page([evalRecord()], EVAL),
    [EVAL]: page([evalRecord({ id: "eval-made-up-0", label: "Older one", status: "failed" })]),
  });
  renderList();

  await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
  await screen.findByRole("link", { name: /Older one/ });
  expect(made.asked).toEqual(["", EVAL]);
  expect(rows()).toHaveLength(2);
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("keeps what it shows when the older evals cannot be read", async () => {
  app({ "": page([evalRecord()], EVAL), [EVAL]: { status: 503, body: { detail: UNAVAILABLE } } });
  renderList();

  await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
  expect(await screen.findByText("Could not load more evals.")).toBeVisible();
  expect(rows()).toHaveLength(1);
});

it("reads again when an eval of theirs changes, and keeps its rows if that read fails", async () => {
  const made = app({ "": page([evalRecord()]) });
  renderList();
  await screen.findByRole("link", { name: /Ticket triage/ });
  expect(streamSubjects()).toContain(NOTICE);
  expect(rows()[0]).toContain("Running");

  made.pages[""] = page([evalRecord({ status: "cancelled", actions: [cancelAction({ enabled: false })] })]);
  act(() => emitChange([NOTICE]));
  await waitFor(() => expect(rows()[0]).toContain("Cancelled"));

  made.pages[""] = { status: 503, body: { detail: UNAVAILABLE } };
  act(() => emitChange([NOTICE]));
  expect(await screen.findByText("Could not refresh your evals.")).toBeVisible();
  expect(rows()[0]).toContain("Cancelled");
});

/** How each row of the mark table is arranged: the list read answers as the row names. */
const MARK_STATES: Record<string, () => Promise<unknown>> = {
  "list pending": async () => {
    vi.stubGlobal("fetch", vi.fn(() => new Promise(() => undefined)));
    renderList();
    await screen.findByRole("region", { name: "Evals" });
  },
  "list read failed": async () => {
    app({ "": { status: 500, body: {} } });
    renderList();
    await screen.findByText("Could not load your evals.");
  },
  "list read": async () => {
    app({ "": page([evalRecord()]) });
    renderList();
    await screen.findByRole("list", { name: "Evals" });
  },
};

it("has an arrangement for every tasks-evals row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("tasks-evals").map((row) => row.state).sort());
});

it.each(markCases("tasks-evals"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/tasks?section=evals");
  await MARK_STATES[state]();
  if (marks) await loadsSent(marks);
  expect(loads()).toHaveLength(marks);
});
