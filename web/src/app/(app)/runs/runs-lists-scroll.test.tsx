import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";

import * as jobsApi from "@/data/client";
import * as reviewsApi from "@/data/human-reviews-client";
import { usePersonNames } from "@/data/person-names-hooks";
import type { Run, RunPage } from "@/data/runs-client";
import * as hooks from "@/data/runs-hooks";

import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";

import { RunsActivity } from "./runs-activity";
import { RunsTable } from "./runs-table";
import { VoidTrialLinks } from "./trial-outcomes";

const routerPush = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: routerPush }) }));
vi.mock("@/components/run-delete", () => ({ RunDeleteMenu: () => null }));
vi.mock("@/data/person-names-hooks", () => ({ usePersonNames: vi.fn(() => ({ data: undefined })) }));
const replica = vi.hoisted(() => ({ mounted: false }));
vi.mock("@/lib/zero-reads", async (importOriginal) => ({ ...(await importOriginal<typeof import("@/lib/zero-reads")>()), useZeroReplica: () => replica.mounted }));
vi.mock("@/data/runs-hooks", () => ({
  useRuns: vi.fn(), useActiveRuns: vi.fn(),
  useCancelRun: () => ({ cancel: vi.fn(), pendingIds: new Set(), errors: new Map() }),
  useRetryAgentRun: () => ({ retry: vi.fn(), pendingIds: new Set(), errors: new Map() }),
}));

/** The table's Only mine filter, at the default the Runs lists open with. */
const MINE = { mineOnly: true, onMineOnlyChange: vi.fn() };

/** A run with the nullable fields the list API returns in production. */
function run(index: number, overrides: Partial<Run> = {}): Run {
  return {
    jobId: `00000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    taskId: `10000000-0000-4000-8000-${String(index).padStart(12, "0")}`,
    taskName: `task-${index}`, taskVersion: null, org: "example", dataset: "example/bench-1",
    agent: "codex", model: "gpt-5.4", status: "succeeded", cancelRequestedAt: null,
    reward: 1, costUsd: 0.36, lastError: null, failureStage: null, failureReason: null,
    failureRetryable: null, retryOfJobId: null, retryOfTrialId: null, replacedByJobId: null,
    replacedByJobStatus: null, submittedAt: "2026-10-30T12:00:00Z", startedAt: null,
    finishedAt: null, submittedBy: "viewer", trialIds: [`20000000-0000-4000-8000-${String(index).padStart(12, "0")}`],
    ...overrides,
  };
}

/** Keep every returned row and the server's pagination metadata. */
function page(items: readonly Run[], offset = 0): RunPage {
  return { items, total: items.length, limit: 50, offset };
}

/** The names read answered with one account, `dev-contributor`, for the next render. */
function nameDevContributor() {
  vi.mocked(usePersonNames).mockReturnValue({
    data: new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
  } as unknown as ReturnType<typeof usePersonNames>);
}

beforeEach(() => {
  routerPush.mockClear();
  vi.mocked(usePersonNames).mockReturnValue({ data: undefined } as ReturnType<typeof usePersonNames>);
  vi.mocked(hooks.useRuns).mockReturnValue({ data: page([]), error: null } as ReturnType<typeof hooks.useRuns>);
  vi.mocked(hooks.useActiveRuns).mockReturnValue({ data: page([]), error: null } as ReturnType<typeof hooks.useActiveRuns>);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const height = this.tagName === "THEAD" ? 30
      : this.tagName === "TR" ? (this.hasAttribute("data-run-row") ? 40 : 25)
        : this.hasAttribute("data-active-benchmark") ? 300
          : this.hasAttribute("data-active-task") ? 170 : this.tagName === "LI" ? 32 : 0;
    return { height } as DOMRect;
  });
  const computedStyle = window.getComputedStyle;
  vi.spyOn(window, "getComputedStyle").mockImplementation((element) => {
    const style = computedStyle(element);
    Object.defineProperty(style, "rowGap", { value: element.classList.contains("gap-2") ? "8px" : element.classList.contains("gap-0.5") ? "2px" : "0px" });
    return style;
  });
});

/** Diagnostic table rows belong to their run, and controls stay outside the scrolling archive. */
it.each([{ grouped: false }, { dataset: "example/bench-1" }])("shows four complete archived runs for scope %j and retains the fifth", (scope) => {
  const items = Array.from({ length: 50 }, (_, index) => run(index + 1, {
    lastError: index === 0 || index === 3 ? `diagnostic ${index + 1}` : null,
  }));
  vi.mocked(hooks.useRuns).mockReturnValue({ data: { ...page(items), total: 100 }, error: null } as ReturnType<typeof hooks.useRuns>);
  render(<RunsTable devUserId="viewer" {...MINE} scope={scope} />);

  const viewport = screen.getByRole("region", { name: "runs" });
  expect(viewport).toHaveStyle({ maxHeight: "240px" });
  expect(viewport).toHaveClass("overflow-auto");
  expect(viewport).toHaveAttribute("tabindex", "0");
  viewport.focus();
  expect(viewport).toHaveFocus();
  expect(within(viewport).getAllByRole("row")).toHaveLength(53);
  expect(within(viewport).getByText("diagnostic 4")).toBeInTheDocument();
  expect(within(viewport).getByRole("link", { name: "example/task-5" })).toHaveAttribute("href", `/trials/${items[4]!.trialIds[0]}`);
  expect(viewport.querySelector("thead")).toHaveClass("sticky", "top-0", "bg-elev");
  expect(viewport).not.toContainElement(screen.getByRole("navigation", { name: "Run pages" }));
  viewport.scrollTop = 125;
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  // The page before came from REST, which has no cursor row to start the next page after.
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50, limit: 50, ...scope }), { start: null });
  expect(viewport.scrollTop).toBe(0);
  viewport.scrollTop = 125;
  fireEvent.change(screen.getByLabelText("Status"), { target: { value: "failed" } });
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 0, status: "failed", ...scope }), { start: undefined });
  expect(viewport.scrollTop).toBe(0);
});

/** The cursor row a window read from Zero hands the page after it. */
const NEXT_CURSOR = { jobId: "00000000-0000-4000-8000-000000000050", submittedAt: 1, statusRank: 4, hasReward: true, bestReward: 1 };

/** The cursor row the window at *offset* ends on, one per page so a repeated start shows. */
const cursorAt = (offset: number) => ({ ...NEXT_CURSOR, jobId: `00000000-0000-4000-8000-${String(offset + 50).padStart(12, "0")}`, submittedAt: offset + 1 });

/** Answer every request with a full page at the offset it asked for, as REST does, carrying the next cursor or not. */
function answerWindowOfFifty(withNext = true, total = 500) {
  const items = Array.from({ length: 50 }, (_, index) => run(index + 1));
  vi.mocked(hooks.useRuns).mockImplementation((_user, query) => ({ data: { ...page(items, query?.offset ?? 0), total, ...(withNext ? { next: cursorAt(query?.offset ?? 0) } : {}) }, error: null }) as ReturnType<typeof hooks.useRuns>);
}

/** Each Next pushes a page start and each Previous gives one back, so the page asked for follows the stack. */
it("asks for one page further per Next and one page back per Previous", () => {
  answerWindowOfFifty();
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  const previous = screen.getByRole("button", { name: "Previous page" });
  const next = screen.getByRole("button", { name: "Next page" });
  expect(screen.getByText("1–50")).toBeInTheDocument();
  expect(previous).toBeDisabled();
  fireEvent.click(next);
  fireEvent.click(next);
  expect(screen.getByText("101–150")).toBeInTheDocument();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 100 }), { start: cursorAt(50) });
  fireEvent.click(previous);
  expect(screen.getByText("51–100")).toBeInTheDocument();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50 }), { start: cursorAt(0) });
  fireEvent.click(previous);
  expect(screen.getByText("1–50")).toBeInTheDocument();
  expect(previous).toBeDisabled();
});

/** A page that carries its next cursor has a next page; one without a cursor is a REST page, whose own total decides. */
it.each([[true, 50, true], [false, 50, false], [false, 120, true]])("with a next cursor %s and total %d, Next is enabled: %s", (withNext, total, enabled) => {
  answerWindowOfFifty(withNext, total);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  const button = screen.getByRole("button", { name: "Next page" });
  if (enabled) expect(button).toBeEnabled();
  else expect(button).toBeDisabled();
});

/** The label states the rows on screen and no total, whatever count the page object carries. */
it("shows only the range of the rows on screen", () => {
  const items = Array.from({ length: 50 }, (_, index) => run(index + 1));
  vi.mocked(hooks.useRuns).mockReturnValue({ data: { ...page(items), total: 500, next: NEXT_CURSOR }, error: null } as ReturnType<typeof hooks.useRuns>);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  expect(screen.getByText("1–50")).toBeInTheDocument();
  expect(screen.queryByText(/ of 500/)).not.toBeInTheDocument();
});

/** The window held while the next one loads still carries the old page's cursor, so a second Next must not push it again. */
it("ignores Next while the window held is not the page asked for", () => {
  const items = Array.from({ length: 50 }, (_, index) => run(index + 1));
  vi.mocked(hooks.useRuns).mockReturnValue({ data: { ...page(items), total: 500, next: NEXT_CURSOR }, error: null } as ReturnType<typeof hooks.useRuns>);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  const next = screen.getByRole("button", { name: "Next page" });
  fireEvent.click(next);
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50 }), { start: NEXT_CURSOR });
  expect(next).toBeDisabled();
  fireEvent.click(next);
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50 }), { start: NEXT_CURSOR });
});

/** A replica cannot continue a page REST gave, which has no cursor row, so a replica that mounts returns the table to the first page it reads. */
it("returns to the first page when a replica mounts after a page REST gave", () => {
  replica.mounted = false;
  answerWindowOfFifty(false, 120);
  const view = render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("51–100")).toBeInTheDocument();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50 }), { start: null });
  replica.mounted = true;
  view.rerender(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  expect(screen.getByText("1–50")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 0 }), { start: undefined });
  replica.mounted = false;
});

/** A mounted replica that answers with REST (a row it cannot parse, a revoked window) pages by offset, so Next must not send it back to page one. */
it("pages a REST fallback past its first page while a replica stays mounted", () => {
  replica.mounted = true;
  answerWindowOfFifty(false, 120);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("51–100")).toBeInTheDocument();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50 }), { start: null });
  replica.mounted = false;
});

/** Runs can leave a page a cursor keeps live, so an empty later page still offers the way back. */
it("keeps Previous on a later page that runs have left", () => {
  answerWindowOfFifty(true, 120);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  vi.mocked(hooks.useRuns).mockReturnValue({ data: { ...page([], 50), total: 50 }, error: null } as ReturnType<typeof hooks.useRuns>);
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("No runs match this filter.")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Previous page" }));
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 50 }), { start: cursorAt(0) });
});

/** A search is a query no replica lists, so its REST pages have no cursor and a mounted replica must not send it back to page one. */
it("pages a search past its first page while a replica is mounted", () => {
  replica.mounted = true;
  answerWindowOfFifty(false, 120);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  fireEvent.change(screen.getByLabelText("Search"), { target: { value: "gpt" } });
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("51–100")).toBeInTheDocument();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ q: "gpt", offset: 50 }), { start: null });
  replica.mounted = false;
});

/** Every narrowing returns to the first page and drops the starts walked so far. */
it.each([
  ["a search", () => fireEvent.change(screen.getByLabelText("Search"), { target: { value: "gpt" } })],
  ["a status", () => fireEvent.change(screen.getByLabelText("Status"), { target: { value: "failed" } })],
  ["a time window", () => fireEvent.change(screen.getByLabelText("Since"), { target: { value: "24" } })],
  ["Only mine", () => fireEvent.click(screen.getByLabelText("Only mine"))],
  ["a sort", () => fireEvent.click(screen.getByRole("button", { name: "Reward" }))],
])("returns to the first page and an empty stack on %s", (_name, narrow) => {
  answerWindowOfFifty();
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  expect(screen.getByText("101–150")).toBeInTheDocument();
  narrow();
  expect(screen.getByText("1–50")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Previous page" })).toBeDisabled();
  expect(hooks.useRuns).toHaveBeenLastCalledWith("viewer", expect.objectContaining({ offset: 0 }), { start: undefined });
});

/** A run of the caller's own fork names the task by its org, an account id, until the names are read. */
it("reads a personal org in the Runs table and the activity list as the person", () => {
  const mine = run(1, { org: "dev-contributor", taskName: "q3-ledger-reconcile-1-fork", status: "running" });
  vi.mocked(hooks.useRuns).mockReturnValue({ data: page([mine]), error: null } as ReturnType<typeof hooks.useRuns>);
  vi.mocked(hooks.useActiveRuns).mockReturnValue({ data: page([mine]), error: null } as ReturnType<typeof hooks.useActiveRuns>);
  nameDevContributor();

  render(<><RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} /><RunsActivity devUserId="viewer" scope={{ grouped: false }} /></>);

  const task = screen.getByRole("button", { name: "Dev Contributor/q3-ledger-reconcile-1-fork" });
  expect(task).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
  expect(usePersonNames).toHaveBeenCalledWith(["dev-contributor"]);
  const people = screen.getAllByText("Dev Contributor");
  expect(people).toHaveLength(2);
  for (const person of people) {
    expect(person.closest("[title]")).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
  }
  expect(screen.getByRole("region", { name: "dev-contributor/q3-ledger-reconcile-1-fork active runs" })).toBeInTheDocument();
});

/** Another user's run with no trial has no link, and still keeps the raw org/name on hover. */
it("keeps the raw org/name on hover for a person's run that links nowhere", () => {
  const theirs = run(1, { org: "dev-contributor", taskName: "q3-ledger-reconcile-1-fork", submittedBy: "someone-else", trialIds: [] });
  vi.mocked(hooks.useRuns).mockReturnValue({ data: page([theirs]), error: null } as ReturnType<typeof hooks.useRuns>);
  nameDevContributor();

  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);

  const person = screen.getByText("Dev Contributor");
  expect(person.closest("a")).toBeNull();
  expect(person.closest("[title]")).toHaveAttribute("title", "dev-contributor/q3-ledger-reconcile-1-fork");
});

/** A run's counts span its outputs, so they link to no single trial's narrower read. */
it("names a multi-trial run's preference without linking it to one of its trials", () => {
  const both = run(1, { humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true },
    trialIds: ["20000000-0000-4000-8000-000000000001", "20000000-0000-4000-8000-000000000002"] });
  const one = run(2, { humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true } });
  vi.mocked(hooks.useRuns).mockReturnValue({ data: page([both, one]), error: null } as ReturnType<typeof hooks.useRuns>);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  const [shared, own] = screen.getAllByText("Preferred 1 of 1 · Leading");
  expect(shared!.closest("a")).toBeNull();
  // A one-trial run opens its votes under the row instead of linking away.
  expect(own!.closest("button")).toHaveAttribute("aria-expanded", "false");
});

/** Review preparation admits a succeeded output with no reward row, so its decisions still show. */
it("reads a reviewed run's preference when its grader wrote no reward", () => {
  const reviewed = run(1, { reward: null, humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true } });
  vi.mocked(hooks.useRuns).mockReturnValue({ data: page([reviewed]), error: null } as ReturnType<typeof hooks.useRuns>);
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  expect(screen.getByRole("button", { name: "Preferred 1 of 1 · Leading: show votes" })).toBeInTheDocument();
  expect(screen.queryByText("not graded")).toBeNull();
});

/** A benchmark's Runs tab opens a reviewed run's votes under its row. */
it("opens a reviewed run's votes in a row under it without opening the run", async () => {
  const reviewed = run(1, { humanPreference: { role: "execution_integrity", reviewEnabled: true, preferred: 1, decided: 1, leading: true } });
  vi.mocked(hooks.useRuns).mockReturnValue({ data: page([reviewed]), error: null } as ReturnType<typeof hooks.useRuns>);
  const picked = { trial_id: reviewed.trialIds[0]!, agent: "grok-build", agent_version: "1.0.70", model: "grok-4.7" };
  vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue({
    trial_id: picked.trial_id, job_id: reviewed.jobId,
    human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1, leading: true },
    decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "B", outcome: "favorite", chosen: true, saved_at: "2026-11-02T22:58:51Z", chosen_runs: [picked] }],
    leaders: [{ ...picked, preferred_count: 1, decided_count: 1 }],
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} /></QueryClientProvider>);
  fireEvent.click(screen.getByRole("button", { name: "Preferred 1 of 1 · Leading: show votes" }));
  const votes = await screen.findByRole("table", { name: "Votes" });
  expect(within(votes).getByText("Favorite")).toBeInTheDocument();
  expect(votes.closest("td")).toHaveAttribute("colspan", "8");
});

/** Each nested activity collection measures its own direct rows, retaining all later entries. */
it("bounds benchmark cards, their tasks, and each task's active runs independently", async () => {
  const items = [
    ...Array.from({ length: 5 }, (_, index) => run(index + 1, { taskName: "task-1", status: "running" })),
    ...Array.from({ length: 4 }, (_, index) => run(index + 6, { taskName: `task-${index + 2}`, status: "running" })),
    ...Array.from({ length: 4 }, (_, index) => run(index + 10, { dataset: `example/bench-${index + 2}`, status: "running" })),
  ];
  vi.mocked(hooks.useActiveRuns).mockReturnValue({ data: page(items), error: null } as ReturnType<typeof hooks.useActiveRuns>);
  render(<RunsActivity devUserId="viewer" scope={{ grouped: false }} />);

  const benchmarks = screen.getByRole("region", { name: "In-progress benchmarks" });
  const tasks = within(benchmarks).getByRole("region", { name: "example/bench-1 tasks" });
  const runs = within(tasks).getByRole("region", { name: "example/task-1 active runs" });
  expect(benchmarks).toHaveStyle({ maxHeight: "1224px" });
  expect(tasks).toHaveStyle({ maxHeight: "680px" });
  expect(runs).toHaveStyle({ maxHeight: "128px" });
  for (const viewport of [benchmarks, tasks, runs]) {
    expect(viewport).toHaveAttribute("tabindex", "0");
    expect(viewport).toHaveClass("overflow-auto");
  }
  expect(within(benchmarks).getByRole("heading", { name: "example/bench-5" })).toBeInTheDocument();
  expect(within(tasks).getByText("example/task-5")).toBeInTheDocument();
  expect(within(runs).getAllByRole("listitem")).toHaveLength(5);
  const entries = within(runs).getAllByRole("button", { name: /codex/ });
  expect(entries).toHaveLength(5);
  const fifth = items[4]!;
  const read = vi.spyOn(jobsApi, "fetchJob").mockResolvedValue({
    id: fifth.jobId, taskId: fifth.taskId!, navigationTaskId: fifth.taskId, status: "running",
    kind: "harbor_run", environment: "docker", submittedAt: fifth.submittedAt,
    cancelRequestedAt: null, estimatedUsd: null, trialIds: fifth.trialIds, liveTrialIds: [],
  });
  fireEvent.click(entries[4]!);
  await waitFor(() => expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${fifth.taskId}?job=${fifth.jobId}`));
  expect(read).toHaveBeenCalledExactlyOnceWith(fifth.jobId, { includeNavigationTask: true });
  read.mockRestore();
});

/** Child-job and lineage diagnostics share the same four-trial viewport and trial destinations. */
it("fits four void trials with their gaps and keeps later trial links", () => {
  const trials = Array.from({ length: 6 }, (_, index) => ({
    trialId: `3000000${index}-0000-4000-8000-000000000001`, exceptionType: "GraderError",
    outcome: "void" as const, rerun: false, regrade: true, regraded: false,
  }));
  render(<VoidTrialLinks trials={trials} />);
  const viewport = screen.getByRole("region", { name: "Void trials" });
  expect(viewport).toHaveStyle({ maxHeight: "134px" });
  expect(viewport).toHaveAttribute("tabindex", "0");
  expect(within(viewport).getAllByRole("listitem")).toHaveLength(6);
  expect(within(viewport).getByRole("link", { name: "void trial 30000004" })).toHaveAttribute("href", `/trials/${trials[4]!.trialId}`);
});

/** How each row of the mark table is arranged: the runs read answers as the row names. */
const MARK_STATES: Record<string, () => void> = {
  "runs pending": () => {
    vi.mocked(hooks.useRuns).mockReturnValue({ data: undefined, error: null } as ReturnType<typeof hooks.useRuns>);
  },
  "runs read failed": () => {
    vi.mocked(hooks.useRuns).mockReturnValue({ data: undefined, error: new Error("runs unavailable") } as ReturnType<typeof hooks.useRuns>);
  },
  "runs cached with a retained failure": () => {
    vi.mocked(hooks.useRuns).mockReturnValue({ data: page([run(1)]), error: new Error("runs unavailable") } as ReturnType<typeof hooks.useRuns>);
  },
  "runs endpoint not deployed": () => {
    vi.mocked(hooks.useRuns).mockReturnValue({ data: null, error: null } as ReturnType<typeof hooks.useRuns>);
  },
  "no runs match": () => {
    vi.mocked(hooks.useRuns).mockReturnValue({ data: page([]), error: null } as ReturnType<typeof hooks.useRuns>);
  },
  "runs read": () => {
    vi.mocked(hooks.useRuns).mockReturnValue({ data: page([run(1)]), error: null } as ReturnType<typeof hooks.useRuns>);
  },
};

it("has an arrangement for every runs-table row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("runs-table").map((row) => row.state).sort());
});

it.each(markCases("runs-table"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/runs");
  MARK_STATES[state]!();
  render(<RunsTable devUserId="viewer" {...MINE} scope={{ grouped: false }} />);
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});
