import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as tracesApi from "@/data/traces-client";
import * as runsApi from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";
import { formatViewerTimestamp } from "@/lib/utils";

import { WorkflowEvents } from "./workflow-events";
import { WorkflowPageView } from "./workflow-page";

const USER = identityStore.PRESETS.contributor.userId;
const WF = "f0000000-0000-4000-8000-000000000001";

const CAME = "2026-12-23T19:31:00Z";
const DELIVERED = "2026-12-23T19:40:00Z";
const NEXT_TRY = "2026-12-23T20:20:00Z";

const UNKNOWN = "What it started isn't known right now.";
const NO_RECORD = "Delivered. Refinement has no record of it.";
const UNAVAILABLE = "Refinement is unavailable. Try again later.";

/** How the app's own delivery of an event stands, delivered at the first try unless told. */
function delivery(state: string, over: Record<string, unknown> = {}) {
  return {
    state, attempts: state === "waiting" ? 0 : 1, next_attempt_at: null,
    delivered_at: state === "delivered" ? DELIVERED : null, problem: null, ...over,
  };
}

/** One row of the app's read, of the run *name* in lane `web`. */
function event(name: string, over: Record<string, unknown> = {}) {
  return {
    id: `e-${name}`, kind: "event", at: CAME, run: { id: `r-${name}`, lane: "web", name },
    delivery: delivery("delivered"),
    result: { outcome: "started", summary: "A round started from this run.", round: "round-1" }, ...over,
  };
}

type Answer = { status?: number; body: unknown };

/** A page of the log as the app answers it. */
function page(events: unknown[], over: { next?: string | null; results?: string } = {}): Answer {
  return { body: { events, next: null, results: "ok", ...over } };
}

/** Stand in for the app's event read; `answer` sees each read's query. */
function app(answer: (query: URLSearchParams) => Answer) {
  const made = { answer, reads: [] as URLSearchParams[] };
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input), "http://localhost");
    if (!url.pathname.endsWith(`/refinement/workflows/${WF}/events`)) throw new Error(`unexpected fetch ${url}`);
    made.reads.push(url.searchParams);
    const { body, status = 200 } = made.answer(url.searchParams);
    return new Response(JSON.stringify(body), { status });
  }));
  return made;
}

/** Mount the log inside the tab's live stream. */
function renderLog() {
  const { Wrapper } = liveWrapper();
  return render(<WorkflowEvents workflowId={WF} userId={USER} />, { wrapper: Wrapper });
}

/** One event's row, by its run's name. */
function row(name: string) {
  return screen.findByRole("listitem", { name });
}

/** What a row says under its time and run. */
async function says(name: string) {
  return Array.from((await row(name)).querySelectorAll("p")).slice(1).map((line) => line.textContent);
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("says different things of a service that could not be asked and of one with no record", async () => {
  const none = event("lost", { result: null });
  app(() => page([none]));
  const first = renderLog();
  expect(await says("lost")).toEqual([NO_RECORD]);
  expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
  first.unmount();

  app(() => page([none], { results: "unavailable" }));
  renderLog();
  expect(await says("lost")).toEqual([UNKNOWN]);
  expect(screen.getByRole("alert")).toHaveTextContent(UNAVAILABLE);
});

it("says what came of each event and how far its delivery got", async () => {
  app(() => page([
    event("started"),
    event("late", { delivery: delivery("delivered", { attempts: 4 }) }),
    event("never-tried", { delivery: delivery("waiting"), result: null }),
    event("retrying", {
      delivery: delivery("retrying", { attempts: 4, next_attempt_at: NEXT_TRY, problem: "Refinement did not answer." }),
      result: null,
    }),
    event("turned-down", { delivery: delivery("refused", { problem: "Refinement refused this end event." }), result: null }),
  ]));
  renderLog();

  expect(await says("started")).toEqual(["A round started from this run."]);
  expect(await says("late")).toEqual([
    "A round started from this run.", `Delivered at ${formatViewerTimestamp(DELIVERED)} after 4 tries.`,
  ]);
  expect(await says("never-tried")).toEqual(["Waiting to be sent."]);
  expect(await says("retrying")).toEqual([
    `Not delivered yet. Tried 4 times, next ${formatViewerTimestamp(NEXT_TRY)}.`, "Refinement did not answer.",
  ]);
  expect(await says("turned-down")).toEqual(["Refinement refused this end event."]);
  const link = within(await row("started")).getByRole("link", { name: "started" });
  expect(link).toHaveAttribute("href", `/tasks/workflows/${WF}/runs/r-started`);
  expect(await row("started")).toHaveTextContent(`${formatViewerTimestamp(CAME)}web`);
});

// Break: the round's id dropped on the way to the row, or a link made where no round is named.
it("links what an event started to that round's plan, and nothing where no round is named", async () => {
  app(() => page([
    event("started"),
    event("off", { result: { outcome: "workflow_off", summary: "The lane is off, so nothing started.", round: null } }),
  ]));
  renderLog();

  const started = within(await row("started")).getByRole("link", { name: "A round started from this run." });
  expect(started).toHaveAttribute("href", `/tasks/workflows/${WF}/rounds/round-1`);
  expect(within(await row("off")).getAllByRole("link").map((link) => link.textContent)).toEqual(["off"]);
});

it("says what an event started is not known only of one the service can hold", async () => {
  app(() => page([
    event("never-tried", { delivery: delivery("waiting"), result: null }),
    event("retrying", { delivery: delivery("retrying", { problem: "Refinement did not answer." }), result: null }),
    event("turned-down", { delivery: delivery("refused", { problem: "Refinement refused this end event." }), result: null }),
  ], { results: "unavailable" }));
  renderLog();

  expect(await says("never-tried")).toEqual(["Waiting to be sent."]);
  expect(await says("retrying")).toEqual(["Not delivered yet. Tried 1 time.", "Refinement did not answer.", UNKNOWN]);
  expect(await says("turned-down")).toEqual(["Refinement refused this end event."]);
});

it("re-reads on the workflow's notice, and on the folder's", async () => {
  const made = app(() => page([event("nightly", { delivery: delivery("waiting"), result: null })]));
  renderLog();
  expect(await says("nightly")).toEqual(["Waiting to be sent."]);
  await waitFor(() => expect(streamSubjects()).toEqual([`refinement:${WF}`, `trace_folder:${WF}`]));

  made.answer = () => page([event("nightly")]);
  act(() => emitChange([`refinement:${WF}`]));
  await waitFor(async () => expect(await says("nightly")).toEqual(["A round started from this run."]));

  made.answer = () => page([]);
  act(() => emitChange([`trace_folder:${WF}`]));
  // `se workflow done` sends no event, so the empty log must not say that it does.
  expect(await screen.findByText(/No end events yet\./)).toHaveTextContent(
    "No end events yet. Your workflow's run-ended request sends one.",
  );
});

it("searches by a name on Enter or on leaving the box, and by the rest as they are picked", async () => {
  const user = userEvent.setup();
  const made = app((query) => (query.size ? page([]) : page([event("nightly")])));
  renderLog();
  await row("nightly");
  const run = screen.getByRole("textbox", { name: "Run" });

  await user.type(run, "cart");
  expect(made.reads).toHaveLength(1);
  await user.keyboard("{Enter}");
  expect(await screen.findByText("No events match.")).toBeInTheDocument();
  expect(Object.fromEntries(made.reads.at(-1)!)).toEqual({ run: "cart" });

  await user.selectOptions(screen.getByRole("combobox", { name: "Outcome" }), "not_delivered");
  fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-12-20" } });
  fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-31" } });
  // The reader's own days: from the first one's start to the start of the day after the last.
  await waitFor(() => expect(Object.fromEntries(made.reads.at(-1)!)).toEqual({
    run: "cart", outcome: "not_delivered",
    from: new Date(2026, 11, 20).toISOString(), to: new Date(2027, 0, 1).toISOString(),
  }));

  await user.clear(run);
  await user.tab();
  await waitFor(() => expect(made.reads.at(-1)!.has("run")).toBe(false));
  expect(made.reads.at(-1)!.get("outcome")).toBe("not_delivered");
});

it("leaves the spaces around a name out of the search", async () => {
  const user = userEvent.setup();
  const made = app((query) => page([event(query.has("run") ? "found" : "nightly")]));
  renderLog();
  await row("nightly");
  const run = screen.getByRole("textbox", { name: "Run" });

  await user.type(run, "  cart {Enter}");
  await row("found");
  expect(run).toHaveValue("cart");

  await user.clear(run);
  await user.type(run, "   ");
  await user.tab();
  expect(await row("nightly")).toBeInTheDocument();
  expect(made.reads.flatMap((query) => query.getAll("run"))).toEqual(["cart"]);
});

// Break: a day at either end of a date box sent as a time the read refuses, in some reader's zone.
it.each(["UTC", "America/New_York", "Europe/Paris", "Pacific/Auckland"])(
  "sends only times the read takes for the days at the ends of a date box, in %s",
  async (zone) => {
    vi.stubEnv("TZ", zone);
    const made = app((query) => (query.size ? page([]) : page([event("nightly")])));
    renderLog();
    await row("nightly");
    const pick = async (label: "From" | "To", day: string) => {
      const before = made.reads.length;
      fireEvent.change(screen.getByLabelText(label), { target: { value: day } });
      await waitFor(() => expect(made.reads.length).toBeGreaterThan(before));
    };

    for (const day of ["0001-01-01", "9999-12-31", "20266-12-20", "275760-09-13"]) {
      await pick("From", day);
      await pick("To", day);
    }
    await pick("From", "0001-01-01");
    await pick("To", "9999-12-31");

    // The read takes the years 1 to 9999 in UTC, and nothing else.
    const taken = (at: string) => Date.parse(at) >= Date.parse("0001-01-01T00:00:00Z") && Date.parse(at) <= Date.parse("9999-12-31T23:59:59.999Z");
    const sent = made.reads.flatMap((query) => [...query.getAll("from"), ...query.getAll("to")]);
    expect(sent.filter((at) => !taken(at))).toEqual([]);
    // The widest search the boxes can ask for, sent last, still spans every event there can be.
    expect(made.reads.at(-1)!.get("from")).toMatch(/^0001-/);
    expect(made.reads.at(-1)!.get("to")).toMatch(/^9999-12-3/);
  },
);

it("says an outcome can't be searched by while the service is down, never that nothing matches", async () => {
  const user = userEvent.setup();
  let down = true;
  app((query) => {
    if (!query.has("outcome")) return page([event("nightly")]);
    return down ? { status: 503, body: { detail: UNAVAILABLE } } : page([event("matched")]);
  });
  renderLog();
  await row("nightly");

  await user.selectOptions(screen.getByRole("combobox", { name: "Outcome" }), "started");
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Can't search by this outcome right now.");
  expect(screen.queryByText("No events match.")).not.toBeInTheDocument();
  expect(screen.queryByRole("listitem")).not.toBeInTheDocument();

  down = false;
  await user.click(within(alert).getByRole("button", { name: "Retry" }));
  expect(await row("matched")).toBeInTheDocument();
});

it("asks for more after the last event, keeps what it shows when that fails, and re-reads from the top", async () => {
  const user = userEvent.setup();
  const made = app((query) => (
    query.has("before") ? { status: 422, body: { detail: "This page of events can't be opened." } }
      : page([event("newest")], { next: "e-newest" })
  ));
  renderLog();
  await row("newest");

  await user.click(screen.getByRole("button", { name: "Show more" }));
  const alert = await screen.findByRole("alert");
  expect(alert).toHaveTextContent("Could not load more events.");
  expect(Object.fromEntries(made.reads.at(-1)!)).toEqual({ before: "e-newest" });
  expect(await row("newest")).toBeInTheDocument();

  // The event the page ended on is gone: the list read again ends on another one.
  made.answer = (query) => (query.has("before") ? page([event("older")]) : page([event("newest-now")], { next: "e-newest-now" }));
  await user.click(within(alert).getByRole("button", { name: "Retry" }));
  await row("newest-now");
  await user.click(screen.getByRole("button", { name: "Show more" }));
  await row("older");
  expect(Object.fromEntries(made.reads.at(-1)!)).toEqual({ before: "e-newest-now" });
  expect(screen.getAllByRole("listitem").map((item) => item.getAttribute("aria-label"))).toEqual(["newest-now", "older"]);
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("keeps the rows it has when a later read fails", async () => {
  const made = app(() => page([event("nightly")]));
  renderLog();
  await row("nightly");
  await waitFor(() => expect(streamSubjects()).toContain(`refinement:${WF}`));

  made.answer = () => ({ status: 500, body: null });
  act(() => emitChange([`refinement:${WF}`]));
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not refresh the event log.");
  expect(await row("nightly")).toBeInTheDocument();
});

it("shows no row of an answer it can't read", async () => {
  app(() => page([event("nightly")], { results: "maybe" }));
  renderLog();
  expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the event log.");
  expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
});

it("is the workflow page's second view, and the runs view never reads it", async () => {
  const folder = { folder_id: WF, owner_id: "someone-else", name: "Refactors", created_at: "2026-12-04T10:00:00Z" };
  vi.spyOn(tracesApi, "fetchTraceFolder").mockResolvedValue({ ...folder, groups: [], refinement: { repository: null } });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);
  const paths: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const { pathname } = new URL(String(input), "http://localhost");
    paths.push(pathname.replace(/^.*?(\/refinement\/)/, "$1"));
    const body = pathname.endsWith("/events") ? page([event("nightly")]).body : { workflows: [], lanes: [], runs: [], rounds: [] };
    return new Response(JSON.stringify(body));
  }));
  const { Wrapper } = liveWrapper();
  const view = render(<WorkflowPageView workflowId={WF} />, { wrapper: Wrapper });
  await screen.findByText("No finished runs yet.");
  const views = within(screen.getByRole("navigation", { name: "Workflow views" }));
  expect(views.getByRole("link", { name: "Runs" })).toHaveAttribute("aria-current", "page");
  expect(views.getByRole("link", { name: "Event log" })).toHaveAttribute("href", `/tasks/workflows/${WF}?view=log`);
  expect(paths).not.toContain(`/refinement/workflows/${WF}/events`);

  // A shared reader gets the same log as the owner.
  view.rerender(<WorkflowPageView workflowId={WF} log />);
  expect(await says("nightly")).toEqual(["A round started from this run."]);
  expect(views.getByRole("link", { name: "Event log" })).toHaveAttribute("aria-current", "page");
  expect(views.getByRole("link", { name: "Runs" })).toHaveAttribute("href", `/tasks/workflows/${WF}`);
  expect(screen.queryByText("No finished runs yet.")).not.toBeInTheDocument();
});
