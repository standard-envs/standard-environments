import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import * as runsApi from "@/data/workflow-runs-client";
import type { WorkflowRun } from "@/data/workflow-runs-client";
import * as identityStore from "@/lib/identity-store";
import { formatViewerTimestamp } from "@/lib/utils";
import { emitChange, installFakeEventSource, liveWrapper, streamSubjects } from "@/lib/live-events.test-support";

import { WorkflowRuns } from "./workflow-runs";

const WORKFLOW = "11111111-1111-4111-8111-111111111111";
const OWNER = identityStore.PRESETS.contributor.userId;

/** One run as the list route returns it. */
function run(overrides: Partial<WorkflowRun> = {}): WorkflowRun {
  return {
    run_id: "22222222-2222-4222-8222-222222222222",
    workflow_id: WORKFLOW,
    lane: "mac",
    folder: "2026-12-22-000000-22222222",
    name: "nightly",
    source_url: null,
    started_at: "2026-12-22T00:00:00Z",
    last_event_at: "2026-12-22T00:02:00Z",
    ended_at: null,
    session_count: 2,
    step_count: 4,
    total_tokens: 1200,
    estimated_cost_usd: 0.18,
    ...overrides,
  };
}

/** Mount the list inside the live stream, as the workflow row does. */
function renderList(owned: boolean) {
  const { Wrapper } = liveWrapper();
  return render(<WorkflowRuns workflowId={WORKFLOW} userId={OWNER} owned={owned} linked={false} />, { wrapper: Wrapper });
}

beforeEach(() => {
  installFakeEventSource();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it("groups runs by lane, newest first, and hides End run from someone the workflow is shared with", async () => {
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([
    run({ run_id: "r-old", name: "older", lane: "mac", started_at: "2026-12-21T00:00:00Z" }),
    run({ run_id: "r-new", name: "newer", lane: "mac", started_at: "2026-12-22T03:00:00Z" }),
    run({ run_id: "r-cloud", name: "cloud-run", lane: "cloud", started_at: "2026-12-22T02:00:00Z" }),
  ]);

  renderList(false);

  const mac = await screen.findByRole("region", { name: "mac lane" });
  const names = within(mac).getAllByRole("link").map((link) => link.textContent);
  expect(names).toEqual(["newer", "older"]);
  expect(within(mac).getByRole("link", { name: "newer" })).toHaveAttribute(
    "href",
    `/tasks/workflows/${WORKFLOW}/runs/r-new`,
  );
  expect(within(mac).getAllByText(/2 sessions/).length).toBe(2);
  expect(screen.getByRole("region", { name: "cloud lane" })).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "End run" })).not.toBeInTheDocument();
});

it("shows a run's estimated cost and replaces it when a newer read arrives", async () => {
  const open = run({ name: "priced", estimated_cost_usd: 0.18 });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([open]);
  const one = vi.spyOn(runsApi, "fetchWorkflowRun");

  renderList(false);
  const row = await screen.findByRole("listitem", { name: "priced" });
  expect(within(row).getByText(/1,200 tokens · estimated \$0\.18/)).toBeInTheDocument();

  one.mockResolvedValue({ ...open, estimated_cost_usd: 1.25, sessions: [] });
  act(() => emitChange([`trace_run:${open.run_id}`]));
  await waitFor(() =>
    expect(within(row).getByText(/estimated \$1\.25/)).toBeInTheDocument(),
  );

  one.mockResolvedValue({ ...open, estimated_cost_usd: null, sessions: [] });
  act(() => emitChange([`trace_run:${open.run_id}`]));
  await waitFor(() => expect(within(row).queryByText(/estimated/)).not.toBeInTheDocument());
  expect(within(row).getByText(/1,200 tokens/)).toBeInTheDocument();
});

it("shows an open run's last event date and clock time and keeps ended rows relative", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-22T00:03:00Z"));
  const open = run({ run_id: "r-open", name: "open-run", last_event_at: "2026-12-22T00:02:00Z" });
  const ended = run({
    run_id: "r-ended",
    name: "ended-run",
    last_event_at: "2026-12-22T00:02:00Z",
    ended_at: "2026-12-22T00:02:30Z",
  });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([open, ended]);

  renderList(false);
  const openRow = await screen.findByRole("listitem", { name: "open-run" });
  expect(openRow).toHaveTextContent(`· ${formatViewerTimestamp(open.last_event_at)}`);
  const endedRow = within(openRow.parentElement!).getByRole("listitem", { name: "ended-run" });
  expect(endedRow).toHaveTextContent("· 1m ago");
});

it("loads the next page on Show more and drops the button when that page is short", async () => {
  const first = Array.from({ length: 50 }, (_, index) =>
    run({ run_id: `r-${index}`, name: `run-${index}`, started_at: `2026-12-22T0${Math.floor(index / 10)}:00:00Z` }),
  );
  const later = run({ run_id: "r-later", name: "later-run", started_at: "2026-12-21T00:00:00Z" });
  const fetch = vi.spyOn(runsApi, "fetchWorkflowRuns").mockImplementation(async (_id, before) =>
    before ? [later] : first,
  );

  renderList(false);
  await userEvent.click(await screen.findByRole("button", { name: "Show more" }));
  expect(await screen.findByRole("link", { name: "later-run" })).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "run-0" })).toBeInTheDocument();
  expect(fetch).toHaveBeenCalledWith(WORKFLOW, "r-49", expect.anything());
  expect(screen.queryByRole("button", { name: "Show more" })).not.toBeInTheDocument();
});

it("shows a new run on a folder notice, one list read per page, and a run notice reads only that run", async () => {
  const open = run({ run_id: "r-open", name: "open-run" });
  const ended = run({ run_id: "r-done", name: "done-run", ended_at: "2026-12-22T00:03:00Z" });
  const list = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([open, ended]);
  const one = vi.spyOn(runsApi, "fetchWorkflowRun");

  renderList(true);
  expect(await screen.findByRole("link", { name: "open-run" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "End run" })).toBeInTheDocument();
  expect(within(screen.getByRole("listitem", { name: "done-run" })).queryByRole("button", { name: "End run" }))
    .not.toBeInTheDocument();
  expect(one).not.toHaveBeenCalled();

  const added = run({ run_id: "r-new", name: "new-run", started_at: "2026-12-22T04:00:00Z" });
  list.mockResolvedValue([added, open, ended]);
  act(() => emitChange([`trace_folder:${WORKFLOW}`]));
  expect(await screen.findByRole("link", { name: "new-run" })).toBeInTheDocument();
  expect(list).toHaveBeenCalledTimes(2);

  one.mockResolvedValue({ ...open, session_count: 5, sessions: [] });
  act(() => emitChange([`trace_run:${open.run_id}`]));
  await waitFor(() => expect(one).toHaveBeenCalledTimes(1));
  expect(one).toHaveBeenCalledWith(WORKFLOW, open.run_id, expect.anything());
  expect(await screen.findByText(/5 sessions/)).toBeInTheDocument();
  expect(list).toHaveBeenCalledTimes(2);

  act(() => emitChange([`trace_run:${ended.run_id}`]));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(one).toHaveBeenCalledTimes(1);
  expect(list).toHaveBeenCalledTimes(2);
});

it("asks before ending a run and shows it ended once the server accepts", async () => {
  const open = run({ name: "nightly" });
  const list = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([open]);
  const end = vi.spyOn(runsApi, "endWorkflowRun").mockResolvedValue({
    run_id: open.run_id,
    ended_at: "2026-12-22T01:00:00Z",
  });

  renderList(true);
  const row = await screen.findByRole("listitem", { name: "nightly" });
  await userEvent.click(within(row).getByRole("button", { name: "End run" }));
  expect(
    within(row).getByText(
      "This closes the run here. It does not stop the agent: steps it still sends are saved. Ending it can start refinement if the lane is on.",
    ),
  ).toBeInTheDocument();
  expect(end).not.toHaveBeenCalled();

  list.mockResolvedValue([{ ...open, ended_at: "2026-12-22T01:00:00Z" }]);
  await userEvent.click(within(row).getAllByRole("button", { name: "End run" })[0]!);
  await waitFor(() => expect(end).toHaveBeenCalledWith(WORKFLOW, "mac", "nightly"));

  act(() => emitChange([`trace_folder:${WORKFLOW}`]));
  await waitFor(() => expect(within(row).getByText("ended")).toBeInTheDocument());
  expect(within(row).queryByRole("button", { name: "End run" })).not.toBeInTheDocument();
});

it("updates a run again after a folder notice reopens it", async () => {
  const open = run({ run_id: "r-open", name: "open-run" });
  const list = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([open]);
  const one = vi.spyOn(runsApi, "fetchWorkflowRun").mockResolvedValue({
    ...open, ended_at: "2026-12-22T01:00:00Z", sessions: [],
  });

  renderList(false);
  const row = await screen.findByRole("listitem", { name: "open-run" });
  act(() => emitChange([`trace_run:${open.run_id}`]));
  await waitFor(() => expect(within(row).getByText("ended")).toBeInTheDocument());

  list.mockResolvedValue([open]);
  act(() => emitChange([`trace_folder:${WORKFLOW}`]));
  await waitFor(() => expect(within(row).getByText("running")).toBeInTheDocument());

  one.mockResolvedValue({ ...open, session_count: 9, sessions: [] });
  act(() => emitChange([`trace_run:${open.run_id}`]));
  await waitFor(() => expect(within(row).getByText(/9 sessions/)).toBeInTheDocument());
  expect(one).toHaveBeenCalledTimes(2);
});

it("keeps the choice open and says so when ending a run fails, and clears the error on Cancel", async () => {
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([run({ name: "nightly" })]);
  vi.spyOn(runsApi, "endWorkflowRun").mockRejectedValue(new Error("down"));

  renderList(true);
  const row = await screen.findByRole("listitem", { name: "nightly" });
  await userEvent.click(within(row).getByRole("button", { name: "End run" }));
  await userEvent.click(within(row).getAllByRole("button", { name: "End run" })[0]!);
  expect(await within(row).findByRole("alert")).toHaveTextContent("Could not end this run.");
  await userEvent.click(within(row).getByRole("button", { name: "Cancel" }));
  await userEvent.click(within(row).getByRole("button", { name: "End run" }));
  expect(within(row).queryByRole("alert")).not.toBeInTheDocument();
});

it("keeps a row's newer single-run update when Show more loads the next page", async () => {
  const first = Array.from({ length: 50 }, (_, index) =>
    run({ run_id: `r-${index}`, name: `run-${index}`, started_at: `2026-12-22T0${Math.floor(index / 10)}:00:00Z` }),
  );
  const later = run({ run_id: "r-later", name: "later-run", started_at: "2026-12-21T00:00:00Z" });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockImplementation(async (_id, before) => {
    if (before) {
      await new Promise((resolve) => setTimeout(resolve, 10));
      return [later];
    }
    return first;
  });
  vi.spyOn(runsApi, "fetchWorkflowRun").mockImplementation(async () => {
    await new Promise((resolve) => setTimeout(resolve, 10));
    return { ...first[0]!, session_count: 5, sessions: [] };
  });

  renderList(false);
  const firstRow = await screen.findByRole("listitem", { name: "run-0" });
  act(() => emitChange([`trace_run:${first[0]!.run_id}`]));
  await waitFor(() => expect(within(firstRow).getByText(/5 sessions/)).toBeInTheDocument());

  await userEvent.click(screen.getByRole("button", { name: "Show more" }));
  expect(await screen.findByRole("link", { name: "later-run" })).toBeInTheDocument();
  expect(within(firstRow).getByText(/5 sessions/)).toBeInTheDocument();
});

it("shows the refresh error and Retry when an empty list fails to refresh", async () => {
  const list = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([]);

  renderList(false);
  expect(await screen.findByText("No runs yet.")).toBeInTheDocument();

  list.mockRejectedValueOnce(new Error("down"));
  act(() => emitChange([`trace_folder:${WORKFLOW}`]));
  await waitFor(() => expect(screen.getByText(/Could not refresh this workflow's runs\./)).toBeInTheDocument());
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  expect(screen.queryByText("No runs yet.")).not.toBeInTheDocument();
});

it("shows gateway cost bare beside uncovered estimates, falls back when null, and updates ended runs live for owners only", async () => {
  const ended = run({
    run_id: "r-ended",
    name: "ended-run",
    ended_at: "2026-12-22T00:05:00Z",
    estimated_cost_usd: 3.5,
    gateway_cost: {
      cost_usd: 2.4,
      cost_usd_known: 3,
      call_count: 3,
      unmatched_session_count: 1,
      unmatched_estimated_cost_usd: 0.5,
    },
  });
  const list = vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([ended]);

  renderList(true);
  const row = await screen.findByRole("listitem", { name: "ended-run" });
  expect(within(row).getByText(/1,200 tokens · \$2\.40 · estimated \$0\.50/)).toBeInTheDocument();
  expect(within(row).queryByText(/estimated \$3\.50/)).not.toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(`gateway_calls:${OWNER}`));

  list.mockResolvedValue([
    {
      ...ended,
      gateway_cost: {
        cost_usd: 0.3,
        cost_usd_known: 2,
        call_count: 3,
        unmatched_session_count: 0,
        unmatched_estimated_cost_usd: null,
      },
    },
  ]);
  act(() => emitChange([`gateway_calls:${OWNER}`]));
  await waitFor(() =>
    expect(within(row).getByText(/1,200 tokens · \$0\.30 known \(2\/3 calls\)/)).toBeInTheDocument(),
  );
  expect(within(row).queryByText(/estimated/)).not.toBeInTheDocument();

  list.mockResolvedValue([
    {
      ...ended,
      gateway_cost: {
        cost_usd: null,
        cost_usd_known: 0,
        call_count: 3,
        unmatched_session_count: 1,
        unmatched_estimated_cost_usd: 3.5,
      },
    },
  ]);
  act(() => emitChange([`gateway_calls:${OWNER}`]));
  await waitFor(() =>
    expect(within(row).getByText(/1,200 tokens · estimated \$3\.50/)).toBeInTheDocument(),
  );
  expect(within(row).queryByText(/Unknown/)).not.toBeInTheDocument();

  cleanup();
  list.mockResolvedValue([run({ run_id: "r-shared", name: "shared-run", estimated_cost_usd: 0.18 })]);
  renderList(false);
  expect(await screen.findByRole("listitem", { name: "shared-run" })).toBeInTheDocument();
  expect(streamSubjects()).not.toContain(`gateway_calls:${OWNER}`);
});

it("shows partial cost session coverage on run list rows and keeps complete runs bare", async () => {
  const partialRun = run({
    run_id: "r-partial",
    name: "partial-run",
    session_count: 3,
    total_sessions: 3,
    priced_sessions: 2,
    estimated_cost_usd: 0.18,
  });
  const fullRun = run({
    run_id: "r-full",
    name: "full-run",
    session_count: 2,
    total_sessions: 2,
    priced_sessions: 2,
    estimated_cost_usd: 0.42,
  });
  vi.spyOn(runsApi, "fetchWorkflowRuns").mockResolvedValue([partialRun, fullRun]);

  renderList(false);
  const partialRow = await screen.findByRole("listitem", { name: "partial-run" });
  expect(partialRow).toHaveTextContent("estimated $0.18 (2 of 3 sessions priced)");
  const fullRow = screen.getByRole("listitem", { name: "full-run" });
  expect(fullRow).toHaveTextContent("estimated $0.42");
  expect(fullRow).not.toHaveTextContent("sessions priced");
});
