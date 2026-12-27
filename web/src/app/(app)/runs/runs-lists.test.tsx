import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Run, RunPage } from "@/data/runs-client";
import * as jobsApi from "@/data/client";
import * as runsApi from "@/data/runs-client";
import { runKeys } from "@/data/runs-hooks";
import * as reviewsApi from "@/data/human-reviews-client";
import * as identityStore from "@/lib/identity-store";

import { formatViewerTimestamp } from "@/lib/utils";
import { RunsLists } from "./runs-lists";

const routerPush = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush }),
}));

const VIEWER = "dev-contributor";
const TASK_ID = "138920ac-ccea-4887-b7f7-d8e53cd0d2f3";
const TRIAL_ID = "9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f";

const EMPTY: RunPage = { items: [], total: 0, limit: 50, offset: 0 };

function run(overrides: Partial<Run> = {}): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId: TASK_ID,
    taskName: "world131-ib-05",
    taskVersion: null,
    org: "apex-agents",
    dataset: "apex-agents/apex-agents",
    agent: "codex",
    model: "gpt-5.4",
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 1,
    costUsd: 0.36,
    lastError: null,
    failureStage: null,
    failureReason: null,
    failureRetryable: null,
    retryOfJobId: null,
    retryOfTrialId: null,
    replacedByJobId: null,
    replacedByJobStatus: null,
    submittedAt: "2026-08-27T02:15:00Z",
    startedAt: "2026-08-27T02:15:04Z",
    finishedAt: "2026-08-27T02:17:41Z",
    submittedBy: VIEWER,
    trialIds: [TRIAL_ID],
    ...overrides,
  };
}

/** The exact detail response for a visible run with a currently authorized task. */
function authorizedJob(displayed: Run): jobsApi.PlatformJob {
  return {
    id: displayed.jobId, taskId: displayed.taskId ?? undefined, navigationTaskId: displayed.taskId,
    kind: "harbor_run", environment: "docker", status: "succeeded", submittedAt: displayed.submittedAt,
    cancelRequestedAt: null, estimatedUsd: null, trialIds: displayed.trialIds, liveTrialIds: [],
  };
}

function pageOf(items: readonly Run[]): RunPage {
  return { items, total: items.length, limit: 50, offset: 0 };
}

/** Make a paged API response with distinct production-shaped run identifiers. */
function archivePage(offset: number): RunPage {
  const items = Array.from({ length: 50 }, (_, index) => {
    const sequence = offset + index + 1;
    const id = String(sequence).padStart(12, "0");
    return run({
      jobId: `3990fc52-2a51-4a02-9a8a-${id}`,
      taskId: `138920ac-ccea-4887-b7f7-${id}`,
      taskName: `world131-ib-${String(sequence).padStart(3, "0")}`,
      trialIds: [`9f1c1f70-1d3f-4a52-9a1e-${id}`],
    });
  });
  return { items, total: 100, limit: 50, offset };
}

function renderRuns(devUserId = VIEWER) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { ...render(<RunsLists devUserId={devUserId} scope={{ grouped: false }} title="individual runs" />, { wrapper: Wrapper }), client };
}


/** The last query object the table sent, which is the server's own filter. */
function lastListQuery(): runsApi.RunQuery {
  const calls = vi.mocked(runsApi.fetchRuns).mock.calls;
  return calls[calls.length - 1]?.[0] as runsApi.RunQuery;
}

/** The last query object the in-progress strip sent. */
function lastActiveQuery(): runsApi.RunQuery {
  const calls = vi.mocked(runsApi.fetchActiveRuns).mock.calls;
  return calls[calls.length - 1]?.[0] as runsApi.RunQuery;
}

beforeEach(() => {
  routerPush.mockClear();
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(EMPTY);
  vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(EMPTY);
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("RunsLists in-progress aggregation", () => {
  it("groups runs in flight benchmark → task → runs", async () => {
    vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(
      pageOf([
        run({ jobId: "a", status: "running", trialIds: [] }),
        run({
          jobId: "b",
          status: "pending",
          taskName: "world226-rm-07",
          trialIds: [],
        }),
        run({
          jobId: "c",
          status: "running",
          dataset: "gair/agencybench",
          org: "agencybench",
          taskName: "legal-01",
          trialIds: [],
        }),
      ]),
    );

    renderRuns();

    const apex = (
      await screen.findByRole("heading", { name: "apex-agents/apex-agents" })
    ).closest("div");
    expect(apex).not.toBeNull();
    expect(apex).toHaveTextContent("apex-agents/world131-ib-05");
    expect(apex).toHaveTextContent("apex-agents/world226-rm-07");
    // The other benchmark's task never appears under this one.
    expect(apex).not.toHaveTextContent("agencybench/legal-01");

    expect(
      screen.getByRole("heading", { name: "gair/agencybench" }),
    ).toBeInTheDocument();
  });

  it("shows a live run's sandbox stage instead of a blanket running", async () => {
    vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(
      pageOf([
        run({
          jobId: "a",
          status: "running",
          stage: "acquiring_capacity",
          trialIds: [],
        }),
        run({
          jobId: "b",
          status: "running",
          stage: "grading",
          taskName: "world226-rm-07",
          trialIds: [],
        }),
      ]),
    );

    renderRuns();

    expect(await screen.findByText("acquiring_capacity")).toBeInTheDocument();
    expect(screen.getByText("grading")).toBeInTheDocument();
    // The status filter still lists "running" as an option; no chip says it.
    const chips = screen
      .queryAllByText("running")
      .filter((element) => element.tagName !== "OPTION");
    expect(chips).toHaveLength(0);
  });

  /** A live workbench control resolves the current task and job on selection. */
  it("re-enters an own live run through its workbench", async () => {
    const displayed = run({ status: "running", trialIds: [] });
    const read = vi.spyOn(jobsApi, "fetchJob").mockResolvedValue(authorizedJob(displayed));
    vi.mocked(runsApi.fetchActiveRuns).mockResolvedValue(pageOf([displayed]));
    renderRuns();

    const entry = await screen.findByRole("button", { name: /codex/ });
    expect(read).not.toHaveBeenCalled();
    entry.focus();
    await userEvent.keyboard("{Enter}");
    expect(read).toHaveBeenCalledExactlyOnceWith(displayed.jobId, { includeNavigationTask: true });
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}?job=${displayed.jobId}`);
  });

  /**
   * "For user runs they should be global while running" (principal item 3) —
   * visible, but the stream authorizes submitter-or-admin, so a stranger's
   * live run is an activity row that goes nowhere rather than a link that
   * 403s.
   */
  it("shows a stranger's live run as an unlinked activity row", async () => {
    vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(
      pageOf([
        run({ status: "running", submittedBy: "someone-else", trialIds: [] }),
      ]),
    );

    renderRuns();

    expect(await screen.findByText("activity")).toBeInTheDocument();
    expect(
      screen.queryByTitle(/trajectory is not readable/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("link", { name: /codex/ }),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /codex/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Execution logs" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Execution logs" })).not.toBeInTheDocument();
  });

  it("says nothing is running rather than leaving the section blank", async () => {
    renderRuns();

    expect(
      await screen.findByText("Nothing is running right now."),
    ).toBeInTheDocument();
  });

  it("names the endpoint while the active route is undeployed", async () => {
    vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(undefined);

    renderRuns();

    expect(await screen.findByText("GET /runs/active")).toBeInTheDocument();
  });
});

describe("RunsLists table", () => {
  /** A retained job may still read after its task has been withdrawn. */
  it("refuses the workbench on deliberate activation while keeping the trial link", async () => {
    const displayed = run();
    const read = vi.spyOn(jobsApi, "fetchJob").mockResolvedValue({
      ...authorizedJob(displayed), navigationTaskId: null,
    });
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([displayed]));
    renderRuns();

    const logs = await screen.findByText("Execution logs");
    expect(read).not.toHaveBeenCalled();
    await userEvent.click(logs);
    expect(read).toHaveBeenCalledExactlyOnceWith(displayed.jobId, { includeNavigationTask: true });
    expect(await screen.findByText("This task is unavailable.")).toHaveAttribute("role", "status");
    expect(routerPush).not.toHaveBeenCalled();
    expect(screen.getByRole("link", { name: "apex-agents/world131-ib-05" })).toHaveAttribute("href", `/trials/${TRIAL_ID}`);
  });

  /** The trial click is newer even while Next is still rendering the Runs view. */
  it("lets the grading trial supersede a held workbench read from Activity", async () => {
    const original = run();
    const active = run({ jobId: "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", status: "running", trialIds: [] });
    const held = Promise.withResolvers<jobsApi.PlatformJob>();
    const read = vi.spyOn(jobsApi, "fetchJob").mockReturnValue(held.promise);
    vi.mocked(runsApi.fetchActiveRuns).mockResolvedValue(pageOf([active]));
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([{ ...original, retryOfTrialId: TRIAL_ID }]));
    renderRuns();

    await userEvent.click(await screen.findByRole("button", { name: /codex/ }));
    expect(read).toHaveBeenCalledExactlyOnceWith(active.jobId, { includeNavigationTask: true });
    const trial = await screen.findByRole("link", { name: "grading retry" });
    expect(trial).toHaveAttribute("href", `/trials/${TRIAL_ID}`);
    await userEvent.click(trial);
    await act(async () => held.resolve(authorizedJob(active)));
    expect(routerPush).not.toHaveBeenCalled();
  });

  /** All reachable nested trial anchors dismiss an earlier table selection before unmount. */
  it.each([
    { name: "table task", anchor: "apex-agents/world131-ib-05", suffix: "" },
    { name: "Activity trial", anchor: /other-harness/, suffix: "" },
    { name: "preference section", anchor: "Awaiting review", suffix: "#human-preference" },
    { name: "vote trial", anchor: "vote-model", suffix: "" },
  ])("keeps a later $name link ahead of a held table workbench read", async ({ name, anchor, suffix }) => {
    const listed = run({ humanPreference: {
      role: "execution_integrity", reviewEnabled: true, preferred: Number(name === "vote trial"),
      decided: Number(name === "vote trial"), leading: name === "vote trial",
    } });
    const active = run({
      jobId: "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", status: "running", submittedBy: "other-account",
      agent: "other-harness",
    });
    const held = Promise.withResolvers<jobsApi.PlatformJob>();
    const read = vi.spyOn(jobsApi, "fetchJob").mockReturnValue(held.promise);
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([listed]));
    vi.mocked(runsApi.fetchActiveRuns).mockImplementation(async (query) => query?.submittedBy ? EMPTY : pageOf([active]));
    const picked = { trial_id: TRIAL_ID, agent: "grok-build", agent_version: "1.0.70", model: "vote-model" };
    vi.spyOn(reviewsApi, "fetchTrialHumanReview").mockResolvedValue({
      trial_id: TRIAL_ID, job_id: listed.jobId,
      human_preference: { machine_result_role: "execution_integrity", review_enabled: true, preferred_count: 1, decided_count: 1, leading: true },
      decisions: [{ reviewer_id: "dev-admin", round_number: 1, label: "B", outcome: "favorite", chosen: true,
        saved_at: "2026-11-02T22:58:51Z", chosen_runs: [picked] }],
      leaders: [],
    });
    renderRuns();
    if (name === "Activity trial") await userEvent.click(await screen.findByLabelText("Only mine"));
    if (name === "vote trial") await userEvent.click(await screen.findByRole("button", { name: /show votes/ }));
    const link = await screen.findByRole("link", { name: anchor });
    expect(link).toHaveAttribute("href", `/trials/${TRIAL_ID}${suffix}`);

    await userEvent.click(await screen.findByRole("button", { name: "Execution logs" }));
    expect(read).toHaveBeenCalledExactlyOnceWith(listed.jobId, { includeNavigationTask: true });
    // Keep the page mounted while the previous request completes.
    link.addEventListener("click", (event) => event.preventDefault(), { once: true });
    await userEvent.click(link);
    await act(async () => held.resolve(authorizedJob(listed)));
    expect(routerPush).not.toHaveBeenCalled();
  });

  /** A later Activity selection owns navigation even if the table responds afterward. */
  it("lets only the latest workbench activation navigate across both lists", async () => {
    const listed = run({ status: "running", trialIds: [] });
    const active = run({ jobId: "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", status: "running", trialIds: [] });
    const held = Promise.withResolvers<jobsApi.PlatformJob>();
    const read = vi.spyOn(jobsApi, "fetchJob").mockReturnValueOnce(held.promise).mockResolvedValueOnce(authorizedJob(active));
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([listed]));
    vi.mocked(runsApi.fetchActiveRuns).mockResolvedValue(pageOf([active]));
    renderRuns();

    const table = await screen.findByRole("table");
    await userEvent.click(within(table).getByRole("button", { name: "apex-agents/world131-ib-05" }));
    expect(within(table).getByRole("status")).toHaveTextContent("Checking task access");
    await userEvent.click(await screen.findByRole("button", { name: /codex/ }));
    await act(async () => held.resolve(authorizedJob(listed)));
    expect(read.mock.calls.map(([id]) => id)).toEqual([listed.jobId, active.jobId]);
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}?job=${active.jobId}`);
  });

  /** Returning to the same viewer or query cannot revive the old selection. */
  it.each(["search", "viewer"] as const)("discards a delayed owning read after a %s round trip", async (change) => {
    const displayed = run();
    const held = Promise.withResolvers<jobsApi.PlatformJob>();
    const read = vi.spyOn(jobsApi, "fetchJob").mockReturnValueOnce(held.promise).mockResolvedValueOnce(authorizedJob(displayed));
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([displayed]));
    renderRuns();
    await userEvent.click(await screen.findByRole("button", { name: "Execution logs" }));
    if (change === "search") {
      const search = screen.getByLabelText("Search");
      fireEvent.change(search, { target: { value: "held" } });
      fireEvent.change(search, { target: { value: "" } });
    } else {
      await act(async () => identityStore.setIdentity(identityStore.PRESETS.lab));
      await act(async () => identityStore.setIdentity(identityStore.PRESETS.contributor));
    }
    await act(async () => held.resolve(authorizedJob(displayed)));
    expect(routerPush).not.toHaveBeenCalled();
    await userEvent.click(await screen.findByRole("button", { name: "Execution logs" }));
    expect(read).toHaveBeenCalledTimes(2);
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}?job=${displayed.jobId}`);
  });

  /** A late positive must not navigate after the visible candidate or window moves. */
  it.each(["candidate", "page"] as const)("discards a delayed positive result after the %s changes", async (change) => {
    const displayed = run();
    const held = Promise.withResolvers<jobsApi.PlatformJob>();
    const read = vi.spyOn(jobsApi, "fetchJob").mockReturnValue(held.promise);
    const later = change === "candidate" ? run({ trialIds: ["a0d4de91-2345-4e97-a4da-c1a6be46d7c5"] }) : run({
      jobId: "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10", trialIds: ["a0d4de91-2345-4e97-a4da-c1a6be46d7c5"],
    });
    vi.mocked(runsApi.fetchRuns).mockImplementation(async (query) => ({
      ...pageOf([query?.offset === 50 ? later : displayed]), total: 100, offset: query?.offset ?? 0,
    }));
    const { client } = renderRuns();
    await userEvent.click(await screen.findByRole("button", { name: "Execution logs" }));
    expect(read).toHaveBeenCalledExactlyOnceWith(displayed.jobId, { includeNavigationTask: true });
    if (change === "page") {
      await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    } else {
      await act(async () => client.setQueriesData<RunPage>({ queryKey: runKeys.list(VIEWER, {}).slice(0, 3) },
        (current) => current && { ...current, items: [later] }));
      expect(screen.getByText("1–1")).toBeInTheDocument();
    }
    await waitFor(() => expect(screen.getByRole("link", { name: "apex-agents/world131-ib-05" }))
      .toHaveAttribute("href", "/trials/a0d4de91-2345-4e97-a4da-c1a6be46d7c5"));
    await act(async () => held.resolve(authorizedJob(displayed)));
    expect(routerPush).not.toHaveBeenCalled();
  });

  /** A positive read for the wrong job or task is never a same-job target. */
  it.each([
    { taskId: "148920ac-ccea-4887-b7f7-d8e53cd0d2f3", navigationTaskId: "148920ac-ccea-4887-b7f7-d8e53cd0d2f3" },
    { id: "7990fc52-2a51-4a02-9a8a-0b4f4f3e2c10" },
    { navigationTaskId: undefined },
    { navigationTaskId: "148920ac-ccea-4887-b7f7-d8e53cd0d2f3" },
  ])("refuses a mismatched or unresolved job target %j", async (other) => {
    const displayed = run({ status: "pending", trialIds: [] });
    const read = vi.spyOn(jobsApi, "fetchJob").mockResolvedValue({ ...authorizedJob(displayed), ...other });
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([displayed]));
    renderRuns();
    const row = (await screen.findByRole("button", { name: "apex-agents/world131-ib-05" })).closest("tr")!;
    await userEvent.click(within(row).getByRole("cell", { name: "codexgpt-5.4" }));
    expect(read).toHaveBeenCalledExactlyOnceWith(displayed.jobId, { includeNavigationTask: true });
    expect(await within(row).findByRole("status")).toHaveTextContent("This task is unavailable.");
    expect(routerPush).not.toHaveBeenCalled();
  });

  /** Temporary errors allow another intentional read and never print the API body. */
  it("retries an access check without displaying the raw refusal", async () => {
    const displayed = run();
    vi.spyOn(jobsApi, "fetchJob").mockRejectedValueOnce(new jobsApi.ApiRequestError("raw private detail", 503))
      .mockResolvedValueOnce(authorizedJob(displayed));
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([displayed]));
    renderRuns();
    const logs = await screen.findByRole("button", { name: "Execution logs" });
    await userEvent.click(logs);
    expect(await screen.findByRole("status")).toHaveTextContent("Could not check task access. Try again.");
    expect(screen.queryByText(/raw private detail/)).not.toBeInTheDocument();
    expect(routerPush).not.toHaveBeenCalled();
    await userEvent.click(logs);
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}?job=${displayed.jobId}`);
  });

  it("offers Delete run on the viewer's own finished run without opening the row", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([run()]));
    const user = userEvent.setup();
    renderRuns();

    await user.click(
      await screen.findByRole("button", { name: "Actions for run 3990fc52" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Delete run…" }),
    ).toBeInTheDocument();
    expect(routerPush).not.toHaveBeenCalled();
  });

  it.each(["pending", "running"] as const)(
    "offers no Delete run on a %s run",
    async (status) => {
      vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
        pageOf([run({ status, trialIds: [] })]),
      );
      renderRuns();

      expect(
        await screen.findByRole("button", {
          name: "Cancel apex-agents/world131-ib-05",
        }),
      ).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Actions for run 3990fc52" }),
      ).toBeNull();
    },
  );

  it("labels another user's readable trial as shared without claiming restricted access", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([run({ submittedBy: "someone-else" })]),
    );
    renderRuns();
    expect(
      await screen.findByRole("link", { name: "apex-agents/world131-ib-05" }),
    ).toHaveAttribute("href", `/trials/${TRIAL_ID}`);
    expect(screen.getByText("shared")).toHaveAttribute(
      "title",
      "Submitted by another user. Open the trial to inspect its results.",
    );
    expect(
      screen.queryByTitle(/trajectory is not readable/),
    ).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Execution logs" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Execution logs" })).not.toBeInTheDocument();
  });

  it.each([TASK_ID, null])("links retry and replacement jobs only for a known task (%s)", async (taskId) => {
    const retryOfJobId = "8990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
    const replacedByJobId = "9990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([run({ taskId, retryOfJobId, replacedByJobId, replacedByJobStatus: "running" })]));
    renderRuns();
    if (taskId) {
      const newerTask = "148920ac-ccea-4887-b7f7-d8e53cd0d2f3";
      const read = vi.spyOn(jobsApi, "fetchJob").mockImplementation(async (id) => authorizedJob(run({ jobId: id, taskId: newerTask })));
      await userEvent.click(await screen.findByRole("button", { name: "agent retry" }));
      await userEvent.click(screen.getByRole("button", { name: "replacement running" }));
      expect(read.mock.calls.map(([id]) => id)).toEqual([retryOfJobId, replacedByJobId]);
      expect(routerPush.mock.calls).toEqual([
        [`/tasks/${newerTask}?job=${retryOfJobId}`], [`/tasks/${newerTask}?job=${replacedByJobId}`],
      ]);
    } else {
      expect(await screen.findByText(`agent retry · ${retryOfJobId}`)).toBeInTheDocument();
      expect(screen.getByText(`replacement running · ${replacedByJobId}`)).toBeInTheDocument();
      expect(screen.queryByRole("link", { name: /agent retry|replacement running/ })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /agent retry|replacement running/ })).not.toBeInTheDocument();
    }
  });

  it("opens the task without an exact job read for a public-only retry row", async () => {
    const retryOfJobId = "8990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([run({ submittedBy: "another-account", retryOfJobId })]));
    renderRuns();
    await userEvent.click(await screen.findByLabelText("Only mine"));
    const task = vi.spyOn(jobsApi, "resolveLaunchTaskId").mockResolvedValueOnce("148920ac-ccea-4887-b7f7-d8e53cd0d2f3").mockResolvedValueOnce(TASK_ID);
    const job = vi.spyOn(jobsApi, "fetchJob");
    const retry = await screen.findByRole("button", { name: "agent retry" });
    await userEvent.click(retry);
    expect(await screen.findByText("This task is unavailable.")).toBeInTheDocument();
    expect(routerPush).not.toHaveBeenCalled();
    await userEvent.click(retry);
    expect(task.mock.calls).toEqual([[TASK_ID], [TASK_ID]]);
    expect(job).not.toHaveBeenCalled();
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}`);
    expect(screen.getByText(retryOfJobId)).toBeInTheDocument();
    expect(screen.getByText(retryOfJobId).closest("a")).toBeNull();
  });

  it("opens the exact source retry for an administrator viewing a shared row", async () => {
    const retryOfJobId = "8990fc52-2a51-4a02-9a8a-0b4f4f3e2c10";
    identityStore.setIdentity(identityStore.PRESETS.admin);
    vi.mocked(runsApi.fetchRuns).mockResolvedValue(pageOf([run({ submittedBy: "another-account", retryOfJobId })]));
    renderRuns(identityStore.PRESETS.admin.userId);
    await userEvent.click(await screen.findByLabelText("Only mine"));
    const read = vi.spyOn(jobsApi, "fetchJob").mockResolvedValue(authorizedJob(run({ jobId: retryOfJobId })));
    await userEvent.click(await screen.findByRole("button", { name: "agent retry" }));
    expect(read).toHaveBeenCalledExactlyOnceWith(retryOfJobId, { includeNavigationTask: true });
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}?job=${retryOfJobId}`);
  });

  it("formats run times in the viewer's timezone", () => {
    expect(
      formatViewerTimestamp("2026-08-27T02:15:00Z", "America/New_York"),
    ).toBe("2026-08-26 22:15 EDT");
  });

  it("uses hour zero rather than hour 24 at local midnight", () => {
    expect(
      formatViewerTimestamp("2026-08-27T04:15:00Z", "America/New_York"),
    ).toBe("2026-08-27 00:15 EDT");
  });

  it("lets the owner cancel an active run from the table", async () => {
    const cancel = vi
      .spyOn(jobsApi, "cancelRun")
      .mockResolvedValue({} as never);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([run({ status: "running", trialIds: [] })]),
    );

    renderRuns();

    await userEvent.click(
      await screen.findByRole("button", {
        name: "Cancel apex-agents/world131-ib-05",
      }),
    );
    expect(cancel).toHaveBeenCalledWith("3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10");
  });

  it("blocks new agent retry after execution downgrade while retaining own cancellation", async () => {
    const retry = vi
      .spyOn(jobsApi, "retryAgentRun")
      .mockResolvedValue({} as never);
    const cancel = vi
      .spyOn(jobsApi, "cancelRun")
      .mockResolvedValue({} as never);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "agent",
          failureRetryable: true,
          canRetryAgent: false,
        }),
        run({
          jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c11",
          status: "running",
          canRetryAgent: false,
        }),
      ]),
    );
    renderRuns();
    const button = await screen.findByRole("button", { name: "Retry agent" });
    expect(button).toBeDisabled();
    await userEvent.click(button);
    expect(retry).not.toHaveBeenCalled();
    await userEvent.click(
      screen.getByRole("button", { name: "Cancel apex-agents/world131-ib-05" }),
    );
    expect(cancel).toHaveBeenCalled();
  });

  it("offers one agent retry only for a typed retryable agent failure", async () => {
    const retry = vi
      .spyOn(jobsApi, "retryAgentRun")
      .mockResolvedValue({} as never);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "agent",
          failureReason: "runner_transport",
          failureRetryable: true,
        }),
      ]),
    );

    renderRuns();
    await userEvent.click(
      await screen.findByRole("button", { name: "Retry agent" }),
    );

    expect(retry).toHaveBeenCalledWith("3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10");
  });

  /** A regrade job ran no agent; rows an older worker stamped at the agent stage still carry one. */
  it("offers no agent retry for a failed regrade stamped as an agent failure", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "agent",
          failureReason: "agent_environment_error",
          failureRetryable: true,
          retryOfTrialId: "6f1c2a9e-4b7d-4e2a-9c1f-2d3e4f5a6b7c",
        }),
      ]),
    );

    renderRuns();

    await screen.findByRole("link", { name: "apex-agents/world131-ib-05" });
    expect(screen.queryByRole("button", { name: "Retry agent" })).toBeNull();
  });

  it("explains a crashed Batch phase instead of an unrecognized reason (Codex, PR 590)", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "grader",
          failureReason: "batch_job_failed",
          failureRetryable: false,
        }),
      ]),
    );

    renderRuns();

    expect(
      await screen.findByText(
        "The phase's Batch VM exited with an error before finishing.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/unrecognized reason/)).toBeNull();
  });

  it("tells a run refused for a missing task secret where to save it", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "agent",
          failureReason: "task_secret_missing",
          failureRetryable: false,
          lastError:
            "task secret missing: HF_TOKEN needs a Hugging Face token; save one in Settings > Credentials",
        }),
      ]),
    );

    renderRuns();

    expect(
      await screen.findByText(
        "A saved login this run needs is missing or cannot be used; check it in Settings > Credentials.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/unrecognized reason/)).toBeNull();
  });

  it("says a reference-solution refusal is a task defect and opens the failed log (STA-67)", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "grader",
          failureReason: "verifier_not_scored",
          failureRetryable: false,
          lastError: "[grade] NOT SCORED: the reference fails here too",
        }),
      ]),
    );

    renderRuns();

    expect(
      await screen.findByText(
        /The task's own reference solution fails this check in this environment/,
      ),
    ).toBeVisible();
    expect(screen.queryByText("The verifier did not score the run.")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Download verifier log" }),
    ).toBeVisible();
  });

  /** Verifies multi-trial failed runs download the correlated failed trial's log. */
  it("opens the correlated failed trial's verifier log on a multi-trial run (STA-67)", async () => {
    const passingTrialId = "11111111-1111-4111-8111-111111111111";
    const failedTrialId = "22222222-2222-4222-8222-222222222222";
    const clientApi = await import("@/data/client");
    const trialStream = await import("@/data/trial-stream");
    const trialSpy = vi.spyOn(clientApi, "fetchApiTrial").mockResolvedValue({
      trial_name: "task__failed",
    } as never);
    const fileSpy = vi
      .spyOn(trialStream, "fetchTrialFileDownload")
      .mockResolvedValue({
        blob: new Blob(["verifier traceback"]),
        filename: "test-stdout.txt",
      } as never);
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "grader",
          failureReason: "verifier_not_scored",
          failureRetryable: false,
          failureTrialId: failedTrialId,
          trialIds: [passingTrialId, failedTrialId],
          lastError: "RewardFileNotFoundError: missing reward.txt",
        }),
      ]),
    );

    renderRuns();

    const button = await screen.findByRole("button", {
      name: "Download verifier log",
    });
    expect(button).toBeVisible();
    await userEvent.click(button);
    await waitFor(() => {
      expect(trialSpy).toHaveBeenCalledWith(failedTrialId, expect.any(String));
      expect(fileSpy).toHaveBeenCalledWith(
        failedTrialId,
        "task__failed/verifier/test-stdout.txt",
      );
    });
  });

  /** Verifies explicit null failureTrialId does not fall back to soleTrialId. */
  it("honors explicit null failureTrialId instead of falling back to a lone visible trial (STA-67)", async () => {
    const visibleTrialId = "11111111-1111-4111-8111-111111111111";
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "grader",
          failureReason: "verifier_not_scored",
          failureRetryable: false,
          failureTrialId: null,
          trialIds: [visibleTrialId],
          lastError: "RewardFileNotFoundError: missing reward.txt",
        }),
      ]),
    );

    renderRuns();

    expect(
      await screen.findByText(/RewardFileNotFoundError: missing reward\.txt/),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Download verifier log" }),
    ).not.toBeInTheDocument();
  });

  /** An agent-stage failure keeps its own label apart from a grader trace. */
  it("labels a failed trial's stored files for an agent-stage failure (STA-67)", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          failureStage: "agent",
          failureReason: "rate_limit",
          failureRetryable: true,
          lastError: "429 Too Many Requests from the model provider",
        }),
      ]),
    );

    renderRuns();

    expect(
      await screen.findByText("The model provider rate-limited the run."),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: "Download verifier log" }),
    ).toBeNull();
  });

  it.each([
    ["verifier_not_scored", "The verifier did not score the run."],
    [
      "grader_exception",
      "The grader raised an error; its text is shown with this failure.",
    ],
  ])(
    "names a grader failure Harbor recorded as %s, never a lost connection",
    /** Render a run failed at the grader with this reason and check its own label shows. */
    async (reason, label) => {
      vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
        pageOf([
          run({
            status: "failed",
            failureStage: "grader",
            failureReason: reason,
            failureRetryable: false,
            lastError:
              "RewardFileNotFoundError: No reward file found at verifier/reward.txt",
          }),
        ]),
      );

      renderRuns();

      expect(await screen.findByText(label)).toBeVisible();
      expect(screen.queryByText(/unrecognized reason/)).toBeNull();
      expect(screen.queryByText(/connection failed/)).toBeNull();
    },
  );

  it("keeps concurrent cancellation requests disabled per run", async () => {
    const cancel = vi
      .spyOn(jobsApi, "cancelRun")
      .mockImplementation(() => new Promise(() => undefined));
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({ status: "running", trialIds: [] }),
        run({
          jobId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
          taskName: "world226-rm-07",
          status: "running",
          trialIds: [],
        }),
      ]),
    );

    renderRuns();

    const first = await screen.findByRole("button", {
      name: "Cancel apex-agents/world131-ib-05",
    });
    const second = screen.getByRole("button", {
      name: "Cancel apex-agents/world226-rm-07",
    });
    await userEvent.click(first);
    await userEvent.click(second);

    expect(cancel).toHaveBeenCalledTimes(2);
    expect(first).toBeDisabled();
    expect(second).toBeDisabled();
  });

  it("shows an accepted cancellation instead of another action", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "running",
          cancelRequestedAt: "2026-08-27T02:16:00Z",
          trialIds: [],
        }),
      ]),
    );

    renderRuns();

    expect(await screen.findByText("cancel requested")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^Cancel / }),
    ).not.toBeInTheDocument();
  });

  it("keeps the run diagnostic visible when cancellation fails", async () => {
    vi.spyOn(jobsApi, "cancelRun").mockRejectedValue(
      new Error("cancel endpoint unavailable"),
    );
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "running",
          lastError: "worker disconnected",
          trialIds: [],
        }),
      ]),
    );

    renderRuns();

    await userEvent.click(
      await screen.findByRole("button", {
        name: "Cancel apex-agents/world131-ib-05",
      }),
    );

    expect(
      await screen.findByText("cancel endpoint unavailable"),
    ).toBeInTheDocument();
    expect(screen.getByText("worker disconnected")).toBeInTheDocument();
  });

  it("does not add a diagnostic row for an empty error string", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([run({ lastError: "" })]),
    );

    renderRuns();

    const taskLink = await screen.findByRole("link", {
      name: "apex-agents/world131-ib-05",
    });
    expect(taskLink.closest("tbody")?.querySelectorAll("tr")).toHaveLength(1);
  });

  it("does not offer cancellation for terminal or other users' runs", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run(),
        run({
          jobId: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
          status: "running",
          submittedBy: "someone-else",
          trialIds: [],
        }),
      ]),
    );

    renderRuns();

    await screen.findAllByText("1.00");
    expect(
      screen.queryByRole("button", { name: /^Cancel / }),
    ).not.toBeInTheDocument();
  });

  it("lists a run with its task, benchmark, agent, reward, and cost", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([run()]));

    renderRuns();

    const row = (
      await screen.findByRole("link", { name: "apex-agents/world131-ib-05" })
    ).closest("tr");
    expect(row).not.toBeNull();
    expect(row).toHaveTextContent("succeeded");
    expect(row).toHaveTextContent("apex-agents/apex-agents");
    expect(row).toHaveTextContent("codex");
    expect(row).toHaveTextContent("1.00");
  });

  it("shows an import's points, label and recorded spend, and links a regrade to its original once", async () => {
    const original = "6f1c2a9e-4b7d-4e2a-9c1f-2d3e4f5a6b7c";
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([run({
      costUsd: null, reward: 0.6, solved: false, retryOfTrialId: original,
      imported: { trialId: TRIAL_ID, sourceTrialId: original, label: "regrade", executed: null, earned: 3, available: 5, usageUsd: 1.25, unpriced: 2, comparison: null },
    })]));

    renderRuns();

    const row = (await screen.findByRole("link", { name: "apex-agents/world131-ib-05" })).closest("tr")!;
    expect(row).toHaveTextContent("3/5");
    expect(row).not.toHaveTextContent("0.60");
    expect(row).toHaveTextContent("$1.25 · partial");
    expect(within(row).getByRole("link", { name: "regrade" })).toHaveAttribute("href", `/trials/${original}`);
    expect(within(row).queryByRole("link", { name: "grading retry" })).not.toBeInTheDocument();
  });

  /**
   * "In runs, we should show some type of an error log, or something as
   * opposed to this" (principal item 5). An errored run is a row carrying its
   * own error, not a gap and not a chip that hides the text.
   */
  it("shows an errored run's server error in the row", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({
          status: "failed",
          reward: null,
          trialIds: [],
          lastError: "worker: image pull failed for ghcr.io/ge/verifier",
        }),
      ]),
    );

    renderRuns();

    expect(
      await screen.findByText(
        "worker: image pull failed for ghcr.io/ge/verifier",
      ),
    ).toBeInTheDocument();
    // An error is explicit, never a failing zero.
    expect(screen.getByRole("cell", { name: "error" })).toBeInTheDocument();
    expect(screen.queryByText("0.00")).not.toBeInTheDocument();
  });

  it.each([
    { status: "succeeded" as const, reward: null, label: "not graded" },
    { status: "cancelled" as const, reward: null, label: "not graded" },
    { status: "failed" as const, reward: 0, label: "error" },
    { status: "succeeded" as const, reward: 0, label: "0.00" },
  ])(
    "labels $status with reward $reward as $label",
    async ({ status, reward, label }) => {
      vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
        pageOf([run({ status, reward })]),
      );
      renderRuns();
      expect(
        await screen.findByRole("cell", { name: label }),
      ).toBeInTheDocument();
    },
  );

  it.each([
    { status: "succeeded" as const, reward: null, label: "Dimension scores available" },
    { status: "succeeded" as const, reward: 0, label: "0.00" },
    { status: "failed" as const, reward: null, label: "error" },
    { status: "cancelled" as const, reward: null, label: "not graded" },
  ])("shows $label for a $status team with dimension scores and reward $reward", async ({ status, reward, label }) => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([run({ agent: "team-harness", status, reward, hasDimensionScores: true })]),
    );
    renderRuns();
    await screen.findByRole("link", { name: "apex-agents/world131-ib-05" });
    expect(screen.getByRole("cell", { name: label })).toBeInTheDocument();
  });

  it("keeps imported points and human preference ahead of dimension scores", async () => {
    const team = { agent: "team-harness", reward: null, hasDimensionScores: true };
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([
      run({ ...team, imported: { trialId: TRIAL_ID, sourceTrialId: null, label: "original", executed: null,
        earned: 3, available: 5, usageUsd: null, unpriced: 0, comparison: null } }),
      run({ ...team, jobId: TASK_ID, trialIds: [], humanPreference: { role: "execution_integrity",
        reviewEnabled: true, preferred: 0, decided: 0, leading: false } }),
    ]));
    renderRuns();
    expect(await screen.findByText("3/5")).toBeInTheDocument();
    expect(screen.getByText("Awaiting review")).toBeInTheDocument();
    expect(screen.queryByText("Dimension scores available")).not.toBeInTheDocument();
  });

  it("colours a run's reward as passing only when its task's pass measure solved it", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(
      pageOf([
        run({ jobId: "solved-run", reward: 1, solved: true }),
        run({ jobId: "unsolved-run", reward: 1, solved: false }),
        run({ jobId: "no-pass-measure-run", reward: 1, solved: null }),
      ]),
    );
    renderRuns();

    const [solved, unsolved, unknown] = await screen.findAllByRole("cell", { name: "1.00" });
    expect(solved).toHaveClass("text-ok");
    expect(unsolved).toHaveClass("text-warn");
    expect(unknown).toHaveClass("text-ok");
  });

  it("routes a finished run to its ingested trial and its submitter logs to the exact job", async () => {
    const displayed = run();
    const read = vi.spyOn(jobsApi, "fetchJob").mockResolvedValue(authorizedJob(displayed));
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([displayed]));

    renderRuns();

    expect(
      await screen.findByRole("link", { name: "apex-agents/world131-ib-05" }),
    ).toHaveAttribute("href", `/trials/${TRIAL_ID}`);
    const logs = screen.getByRole("button", { name: "Execution logs" });
    expect(logs).not.toHaveAttribute("href");
    await userEvent.click(logs);
    expect(read).toHaveBeenCalledExactlyOnceWith(displayed.jobId, { includeNavigationTask: true });
    expect(routerPush).toHaveBeenCalledExactlyOnceWith(`/tasks/${TASK_ID}?job=${displayed.jobId}`);
  });

  it("sends the search to the server rather than filtering a page client-side", async () => {
    renderRuns();

    await userEvent.type(await screen.findByLabelText("Search"), "ledger");

    await waitFor(() => expect(lastListQuery().q).toBe("ledger"));
  });

  it("sends the status filter as a server parameter", async () => {
    renderRuns();

    await userEvent.selectOptions(
      await screen.findByLabelText("Status"),
      "failed",
    );

    await waitFor(() => expect(lastListQuery().status).toBe("failed"));
  });

  /** One Only mine box starts checked for the list and the strip together, and clearing it widens both. */
  it("opens the list and the in-progress strip on the caller's own runs, and widens both on request", async () => {
    renderRuns();

    const mine = await screen.findByLabelText("Only mine");
    expect(mine).toBeChecked();
    await waitFor(() => expect(lastListQuery().submittedBy).toBe(VIEWER));
    expect(lastActiveQuery().submittedBy).toBe(VIEWER);

    await userEvent.click(mine);

    await waitFor(() => expect(lastListQuery().submittedBy).toBeUndefined());
    await waitFor(() => expect(lastActiveQuery().submittedBy).toBeUndefined());
  });

  /** A status change keeps the submitter, so the list holds its page while the next read loads. */
  it("holds the list's page while a status change of the same submitter reloads", async () => {
    const first = run({ jobId: "first", taskName: "first-task" });
    const next = run({ jobId: "next", taskName: "next-task", status: "failed" });
    vi.spyOn(runsApi, "fetchActiveRuns").mockResolvedValue(pageOf([]));
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([first]));
    renderRuns();
    expect((await screen.findAllByText(/first-task/)).length).toBeGreaterThan(0);

    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    vi.spyOn(runsApi, "fetchRuns").mockImplementation(async () => { await gate; return pageOf([next]); });
    await userEvent.selectOptions(screen.getByLabelText("Status"), "failed");

    await waitFor(() => expect(lastListQuery().status).toBe("failed"));
    expect(screen.queryAllByText(/first-task/).length).toBeGreaterThan(0);
    release();
    expect((await screen.findAllByText(/next-task/)).length).toBeGreaterThan(0);
  });

  /** Re-checking Only mine takes the other account's run off the list and the strip at once,
   *  while the filtered read is still held. */
  it("drops the other filter's page from the list and the strip while Only mine reloads", async () => {
    const own = run({ jobId: "own", taskName: "own-task", status: "running", trialIds: [] });
    const other = run({ jobId: "other", taskName: "other-task", status: "running", submittedBy: "someone-else", trialIds: [] });
    /** The page the API returns for a query: the viewer's own run when it names a submitter, else both. */
    const pageFor = (query: runsApi.RunQuery = {}) => pageOf(query.submittedBy ? [own] : [own, other]);
    vi.spyOn(runsApi, "fetchRuns").mockImplementation(async (query) => pageFor(query));
    vi.spyOn(runsApi, "fetchActiveRuns").mockImplementation(async (query) => pageFor(query));
    renderRuns();
    const box = await screen.findByLabelText("Only mine");
    // The strip's header and its benchmark row each carry the count.
    expect(await screen.findAllByText("1 in flight")).not.toHaveLength(0);
    await userEvent.click(box);
    expect(await screen.findAllByText("2 in flight")).not.toHaveLength(0);
    expect((await screen.findAllByText(/other-task/)).length).toBeGreaterThan(0);

    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    /** The same page, returned only after `release()`. */
    const held = async (query: runsApi.RunQuery = {}) => { await gate; return pageFor(query); };
    vi.spyOn(runsApi, "fetchRuns").mockImplementation(held);
    vi.spyOn(runsApi, "fetchActiveRuns").mockImplementation(held);
    await userEvent.click(box);

    await waitFor(() => expect(lastActiveQuery().submittedBy).toBe(VIEWER));
    expect(screen.queryAllByText("2 in flight")).toHaveLength(0);
    expect(screen.queryAllByText(/other-task/)).toHaveLength(0);
    release();
    expect(await screen.findAllByText("1 in flight")).not.toHaveLength(0);
    expect(screen.queryAllByText(/other-task/)).toHaveLength(0);
  });

  it("sorts on the server and flips the order on a second click", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([run()]));

    renderRuns();

    const reward = await screen.findByRole("button", { name: /Reward/ });
    await userEvent.click(reward);
    await waitFor(() =>
      expect(lastListQuery()).toMatchObject({ sort: "reward", order: "desc" }),
    );

    await userEvent.click(screen.getByRole("button", { name: /Reward/ }));
    await waitFor(() =>
      expect(lastListQuery()).toMatchObject({ sort: "reward", order: "asc" }),
    );

    const header = screen.getByRole("button", { name: /Reward/ }).closest("th");
    expect(header).toHaveAttribute("aria-sort", "ascending");
  });

  it("says the Reward order follows the grader, which a reviewed run's preference cell hides", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(pageOf([run()]));

    renderRuns();

    expect(await screen.findByRole("button", { name: /Reward/ })).toHaveAttribute(
      "title", expect.stringContaining("grader's reward"),
    );
  });

  it("returns to the first page whenever a filter narrows", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [run()],
      total: 500,
      limit: 50,
      offset: 0,
    });

    renderRuns();

    await userEvent.click(
      await screen.findByRole("button", { name: "Next page" }),
    );
    await waitFor(() => expect(lastListQuery().offset).toBe(50));

    await userEvent.selectOptions(screen.getByLabelText("Status"), "running");
    await waitFor(() => expect(lastListQuery().offset).toBe(0));
  });

  it("resets the placeholder viewport when the returned archive page changes", async () => {
    let resolveNextPage!: (page: RunPage) => void;
    const nextPage = new Promise<RunPage>((resolve) => {
      resolveNextPage = resolve;
    });
    vi.spyOn(runsApi, "fetchRuns").mockImplementation((query) =>
      query?.offset === 50 ? nextPage : Promise.resolve(archivePage(0)),
    );

    renderRuns();

    expect(await screen.findByText("1–50")).toBeInTheDocument();
    const viewport = screen.getByRole("region", { name: "individual runs" });
    expect(
      within(viewport).getByRole("link", {
        name: "apex-agents/world131-ib-001",
      }),
    ).toBeInTheDocument();

    viewport.scrollTop = 125;
    await userEvent.click(screen.getByRole("button", { name: "Next page" }));
    await waitFor(() => expect(lastListQuery().offset).toBe(50));
    expect(viewport.scrollTop).toBe(0);

    viewport.scrollTop = 180;
    expect(
      within(viewport).getByRole("link", {
        name: "apex-agents/world131-ib-001",
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("1–50")).toBeInTheDocument();
    expect(viewport.scrollTop).toBe(180);

    resolveNextPage(archivePage(50));

    expect(
      await within(viewport).findByRole("link", {
        name: "apex-agents/world131-ib-051",
      }),
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByText("51–100")).toBeInTheDocument(),
    );
    expect(viewport.scrollTop).toBe(0);
    expect(
      within(viewport).queryByRole("link", {
        name: "apex-agents/world131-ib-001",
      }),
    ).not.toBeInTheDocument();

    const paging = screen.getByRole("navigation", { name: "Run pages" });
    expect(viewport).not.toContainElement(paging);
    expect(
      within(paging).getByRole("button", { name: "Next page" }),
    ).toBeDisabled();
  });

  it("prints the real window and no total", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue({
      items: [run()],
      total: 500,
      limit: 50,
      offset: 0,
    });

    renderRuns();

    expect(await screen.findByText("1–1")).toBeInTheDocument();
  });

  it("names the endpoint while the runs router is undeployed", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockResolvedValue(undefined);

    renderRuns();

    expect(await screen.findByText("GET /runs")).toBeInTheDocument();
  });

  it("reports a failure as an alert rather than an empty table", async () => {
    vi.spyOn(runsApi, "fetchRuns").mockRejectedValue(
      new Error("Runs request failed with HTTP 503"),
    );

    renderRuns();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Runs request failed with HTTP 503");
    expect(within(alert).queryByRole("table")).not.toBeInTheDocument();
  });
});
