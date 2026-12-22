import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { openWithRetainedFailure } from "@/test/retained-failure";
import { createPromptWorkspaceTestFixture, SKILL, twoTasks } from "@/components/prompts-workspace.test-support";
import { promptWorkspaceKeys } from "@/data/prompt-workspaces-hooks";
import { DRAFT, REVISION, TASK } from "@/data/prompt-workspaces.test-support";
import { focusManager, onlineManager, QueryClient } from "@tanstack/react-query";
import { installTestDialog } from "@/components/training-export/test-dialog";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, onTestFinished, vi } from "vitest";

import * as leaderboardApi from "@/data/custom-benchmark-leaderboard";
import * as roundsApi from "@/data/custom-benchmark-rounds-client";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import * as modelGroupsApi from "@/data/leaderboard-model-groups";
import { customBenchmarkKeys } from "@/data/custom-benchmarks-hooks";
import {
  BENCHMARK_TAXONOMY,
  TEST_TAXONOMY,
  WIDE_CAPABILITIES,
  customBenchmark,
  zeroCustomBenchmark,
} from "@/data/custom-benchmarks.test-support";

import * as runGroupsApi from "@/data/run-groups-client";
import type { Run } from "@/data/runs-client";
import * as runsApi from "@/data/runs-client";
import type { BenchmarkSource } from "@/data/run-groups-client";
import * as promptsApi from "@/data/prompt-workspaces-client";
import * as personNamesApi from "@/data/person-names-client";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as identityStore from "@/lib/identity-store";
import * as taskQaApi from "@/data/task-qa-client";

import { MAX_SUBSET_TASKS } from "../../../runs/benchmark-run-launcher";
import { CustomBenchmarkDetail } from "./custom-benchmark-detail";

const synced = vi.hoisted(
  /** Hold mutable stub state for Zero read and client mocks in benchmark detail tests. */
  () => ({
    zero: undefined as unknown,
    benchmark: undefined as unknown,
    members: undefined as unknown,
    /** Stub Zero client invalidation by closing the passed client handle. */
    invalidate: (client: { close: () => Promise<void> }) => {
      void client.close();
    },
  }),
);
// Task QA's launch switch lets the caller in; the tab's owner rule is what these cover.
const qaAccess = vi.hoisted(() => ({ known: true, shown: true, needsPick: false, closed: false, failed: false }));
vi.mock("@/data/chat-access", () => ({ useChatAccess: () => qaAccess }));
vi.mock("@/lib/zero-reads", /** Provide controllable Zero read stubs for benchmark detail tests. */ async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/zero-reads")>()),
  /** Return current stubbed Zero custom benchmark row or revocation sentinel. */
  useZeroCustomBenchmark: () => synced.benchmark,
  /** Return current stubbed Zero custom member list when set. */
  useZeroCustomMemberList: () => synced.members,
  /** Disable replicated run group list by default. */
  useZeroRunGroupList: () => undefined,
  /** Disable replicated repo sources so detail tests use stubbed REST sources. */
  useZeroRepoSources: () => undefined,
  /** Disable replicated repo imports so detail tests use stubbed REST imports. */
  useZeroRepoImports: () => undefined,
  /** Disable replicated person names so REST answers. */
  useZeroPersonNames: () => ({ rows: undefined, held: false }),
  /** Return stub invalidation callback. */
  useInvalidateZeroReadClient: () => synced.invalidate,
  /** Return stub Zero client handle. */
  useZeroReadClient: () => synced.zero,
  zeroReadQueries: { leaderboards: { /** Return stub leaderboard page query key. */ page: (args: unknown) => args } },
}));

const routerPush = vi.hoisted(() => vi.fn());
const routerReplace = vi.hoisted(() => vi.fn());

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: routerPush, replace: routerReplace }),
  useSearchParams: () => new URLSearchParams(window.location.search),
  usePathname: () => window.location.pathname,
}));

/* Both run surfaces have their own suites; here they only echo their props. */
vi.mock("../../../runs/benchmark-run-launcher", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../../runs/benchmark-run-launcher")>()),
  /** The launcher, reduced to the source, selection and counts it was handed. */
  BenchmarkRunLauncher: (props: {
    source: BenchmarkSource;
    taskSelection: unknown;
    selectedTaskCount: number;
    totalTaskCount: number;
    resultKey?: string;
    onLaunchingChange?: (launching: boolean) => void;
  }) => (
    <section aria-label="Launch benchmark">
      <output data-testid="result-key">{props.resultKey}</output>
      <button type="button" onClick={() => props.onLaunchingChange?.(true)}>
        Start mocked launch
      </button>
      <button type="button" onClick={() => props.onLaunchingChange?.(false)}>
        Finish mocked launch
      </button>
      <pre data-testid="launch">
        {JSON.stringify({
          source: props.source,
          selection: props.taskSelection,
          count: `${props.selectedTaskCount}/${props.totalTaskCount}`,
        })}
      </pre>
    </section>
  ),
}));
vi.mock("@/components/benchmark-analyze", () => ({
  /** The Analyze view, reduced to whether it may offer Refine. */
  BenchmarkAnalyze: (props: { canRefine?: boolean }) => <p>refine offered: {String(props.canRefine)}</p>,
}));
vi.mock("../../../runs/benchmark-runs", () => ({
  /** The runs view, reduced to the source it was handed. */
  BenchmarkRuns: (props: { source: BenchmarkSource; initialGroupId?: string }) => (
    <p data-group-id={props.initialGroupId}>runs for {props.source.kind} {props.source.id}</p>
  ),
}));

import {
  BENCHMARK_ID,
  groupPage,
  member,
  renderDetail,
  reopenableDetail,
  rowNames,
  runGroupWith,
  serve,
} from "./custom-benchmark-detail.test-support";
import { emitChange, FakeSource, installFakeEventSource, LiveQueryProvider, markReady, streamSubjects } from "@/lib/live-events.test-support";
import {
  page as modelPage, row as modelRow, saved as savedModel, settings as modelSettings, SETUP as MODEL_SETUP,
} from "@/components/leaderboard-model-groups.test-support";
import { revealInApp } from "@/lib/docs-reveal.test-support";

/** A batch page as the server sends it when it has no totals to report. */
const NO_RUN_TOTALS = { configurations: [], gradeCounts: {}, scoresUpdating: false, scoresStale: false } as const;

beforeEach(/** Reset Zero stubs and default API mocks before each detail test. */ () => {
  synced.zero = undefined;
  synced.benchmark = undefined;
  synced.members = undefined;
  Object.assign(qaAccess, { known: true, shown: true, needsPick: false, closed: false, failed: false });
  // No repository keeps these benchmarks, so the repository panel stays empty.
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  routerReplace.mockReset();
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
});

afterEach(() => {
  window.history.replaceState(null, "", "/");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  routerPush.mockReset();
});

/** The id `runGroupWith` gives a group when none is named. */
const GROUP = "11111111-0000-4000-8000-0000000000aa";

/** Mark the tab's stream ready once it asks for the viewer's comparison definitions, which the first group read waits on. */
async function readyDefinitions(userId = identityStore.PRESETS.contributor.userId) {
  await waitFor(() => expect(streamSubjects()).toContain(`comparison_definition:${BENCHMARK_ID}:${userId}`));
  await act(async () => { markReady(); });
}

/** Confirm the stream covers both Run scores subjects before answering the first read. */
async function readyScores() {
  expect(streamSubjects()).toEqual(expect.arrayContaining(["scores", `user_runs:${identityStore.PRESETS.contributor.userId}`]));
  await act(/** Admit the requested subjects together. */ async () => { markReady(); });
}

it("heads a Multiple benchmark with every domain and every capability, joined", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(BENCHMARK_TAXONOMY);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({
      taskCount: 1,
      domainKeys: ["multiple", "software_computing", "finance_accounting"],
      capabilityKeys: WIDE_CAPABILITIES.map((term) => term.key),
    }),
  );

  renderDetail();

  const capabilities = await screen.findByText(WIDE_CAPABILITIES.map((term) => term.label).join(", "));
  expect(capabilities.tagName).toBe("DD");
  const domains = screen.getByText("Multiple, Software & Computing, Finance & Accounting");
  expect(domains.tagName).toBe("DD");
});

it("reads a personal org in the Tasks table as the person, with the raw org/name on hover", async () => {
  serve([member(1)]);
  const names = vi.spyOn(personNamesApi, "fetchPersonNames").mockResolvedValue(
    new Map([["dev-contributor", { name: "Dev Contributor", role: "contributor" }]]),
  );

  renderDetail();

  const label = await screen.findByTitle("dev-contributor/task-1-fork");
  expect(label).toHaveTextContent("Dev Contributor/task-1-fork");
  expect(names).toHaveBeenCalledWith(["dev-contributor"], expect.any(AbortSignal));
});

it("moves a task down and saves the full order", async () => {
  serve([member(1), member(2), member(3)]);
  const order = vi
    .spyOn(customBenchmarksApi, "setCustomBenchmarkOrder")
    .mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));

  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork", "task-3-fork"]);
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(order).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2).task.id, member(1).task.id, member(3).task.id],
    [member(1).task.id, member(2).task.id, member(3).task.id],
  );
});

it("removes a task only after confirming, then saves without it", async () => {
  serve([member(1), member(2)]);
  const order = vi
    .spyOn(customBenchmarksApi, "setCustomBenchmarkOrder")
    .mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Remove from benchmark");
  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork"]);
  await user.click(screen.getByRole("button", { name: "Remove task-1-fork" }));

  expect(rowNames()).toEqual(["task-2-fork"]);
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(order).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2).task.id],
    [member(1).task.id, member(2).task.id],
  );
});

it("keeps a row's destructive actions in its menu, not on the row", async () => {
  // The principal: a Delete button on every row was too blunt; the row reads ↑ ↓ ⋯.
  serve([member(1)]);
  const user = userEvent.setup();

  renderDetail();
  await screen.findByRole("button", { name: "Actions for task-1-fork" });
  expect(screen.queryByRole("button", { name: /^(Delete|Remove) task-1-fork$/ })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Actions for task-1-fork" }));

  expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual([
    "Move to top",
    "Move to bottom",
    "Remove from benchmark",
    "Delete task…",
  ]);
});

it("puts focus on Keep when a menu choice turns the row into a confirm", async () => {
  // Review (PR 850): the chosen menu item vanished with the menu, so focus fell to the page.
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Actions for task-1-fork" }));
  await user.keyboard("{Enter}");
  expect(screen.getByRole("button", { name: "Keep" })).toHaveFocus();
  await user.keyboard("{Enter}");
  await user.click(screen.getByRole("button", { name: "Actions for task-1-fork" }));
  await user.keyboard("{ArrowDown}{Enter}");

  expect(screen.getByRole("button", { name: "Keep" })).toHaveFocus();
});

it("deletes a task version only after a preview that counts what goes", async () => {
  serve([member(1), member(2)]);
  const preview = vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockResolvedValue({
    name: "dev-contributor/task-1-fork",
    version: 1,
    runCount: 2,
    trialCount: 2,
    benchmarkCount: 1,
    runGroupCount: 1,
    previewToken: "token-1",
  });
  const remove = vi.spyOn(customBenchmarksApi, "deleteTask").mockResolvedValue(undefined);
  const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Delete task…");

  expect(preview).toHaveBeenCalledWith(member(1).task.id);
  expect(await screen.findByText(/with 2 runs and 2 trials \(scores included\)/)).toBeInTheDocument();
  // Review (PR 844): "It leaves 1 run group" read as the group staying, though a sole-member one goes.
  expect(screen.getByText(/comes out of 1 benchmark and 1 run group/)).toBeInTheDocument();
  expect(remove).not.toHaveBeenCalled();
  serve([member(2)]);
  await user.click(screen.getByRole("button", { name: "Delete task" }));

  expect(remove).toHaveBeenCalledWith(member(1).task.id, "token-1");
  await waitFor(() => expect(rowNames()).toEqual(["task-2-fork"]));
  // Review (PR task-delete): the purged runs and changed groups leave no stale reads.
  // Review (PR 844): the task list and repository import views also held the deleted version.
  for (const key of ["runs", "run-groups", "run-group", "tasks", "repo-sources"]) {
    expect(invalidate).toHaveBeenCalledWith({ queryKey: [key] });
  }
});

it("retries a failed delete with a fresh preview, since the first token is spent", async () => {
  // Review (PR task-delete): the dialog kept the spent token, so Delete task never retried.
  serve([member(1)]);
  const counts = {
    name: "dev-contributor/task-1-fork",
    version: 1,
    runCount: 2,
    trialCount: 2,
    benchmarkCount: 1,
    runGroupCount: 1,
  };
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion")
    .mockResolvedValueOnce({ ...counts, previewToken: "token-1" })
    .mockResolvedValueOnce({ ...counts, runCount: 1, previewToken: "token-2" });
  const remove = vi
    .spyOn(customBenchmarksApi, "deleteTask")
    .mockRejectedValueOnce(
      new customBenchmarksApi.CustomBenchmarkRequestError(
        "1 runs could not be deleted; the task was kept, so preview again to retry them",
        409,
      ),
    )
    .mockResolvedValueOnce(undefined);
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Delete task…");
  await user.click(await screen.findByRole("button", { name: "Delete task" }));

  expect(await screen.findByRole("alert")).toHaveTextContent("could not be deleted");
  expect(await screen.findByText(/with 1 run and 2 trials/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Delete task" }));
  expect(remove).toHaveBeenLastCalledWith(member(1).task.id, "token-2");
});

it("drops the row when a delete's response was lost but the version is gone", async () => {
  // Review (PR 844): the 404 re-preview restored the deleted row with an error.
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion")
    .mockResolvedValueOnce({
      name: "dev-contributor/task-1-fork",
      version: 1,
      runCount: 0,
      trialCount: 0,
      benchmarkCount: 1,
      runGroupCount: 0,
      previewToken: null,
    })
    .mockRejectedValueOnce(
      new customBenchmarksApi.CustomBenchmarkRequestError("no task of yours to delete", 404),
    );
  vi.spyOn(customBenchmarksApi, "deleteTask").mockRejectedValueOnce(new TypeError("Failed to fetch"));
  const invalidate = vi.spyOn(QueryClient.prototype, "invalidateQueries");
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Delete task…");
  serve([member(2)]);
  await user.click(await screen.findByRole("button", { name: "Delete task" }));

  await waitFor(() => expect(rowNames()).toEqual(["task-2-fork"]));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["tasks"] });
});

it("lets Keep close a failed delete while its fresh preview is still counting", async () => {
  // Review (PR 844): the spent preview stayed busy during the re-preview, so Keep was disabled.
  serve([member(1)]);
  const counts = {
    name: "dev-contributor/task-1-fork",
    version: 1,
    runCount: 1,
    trialCount: 1,
    benchmarkCount: 1,
    runGroupCount: 0,
  };
  let answer: (preview: customBenchmarksApi.TaskDeletionPreview) => void = () => {};
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion")
    .mockResolvedValueOnce({ ...counts, previewToken: "token-1" })
    .mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
  vi.spyOn(customBenchmarksApi, "deleteTask").mockRejectedValueOnce(
    new customBenchmarksApi.CustomBenchmarkRequestError("the task changed; preview again", 409),
  );
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Delete task…");
  await user.click(await screen.findByRole("button", { name: "Delete task" }));
  const keep = await screen.findByRole("button", { name: "Keep" });
  await waitFor(() => expect(keep).toBeEnabled());
  await user.click(keep);
  await act(async () => answer({ ...counts, previewToken: "token-2" }));

  expect(screen.queryByRole("button", { name: "Delete task" })).not.toBeInTheDocument();
});

it("keeps a dismissed delete closed when its slow preview arrives", async () => {
  // Review (PR task-delete): Keep during a slow preview was undone when it resolved.
  serve([member(1)]);
  let answer: (preview: customBenchmarksApi.TaskDeletionPreview) => void = () => {};
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockReturnValue(
    new Promise((resolve) => {
      answer = resolve;
    }),
  );
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Delete task…");
  await user.click(await screen.findByRole("button", { name: "Keep" }));
  answer({
    name: "dev-contributor/task-1-fork",
    version: 1,
    runCount: 2,
    trialCount: 2,
    benchmarkCount: 1,
    runGroupCount: 1,
    previewToken: "token-1",
  });

  await waitFor(() =>
    expect(screen.queryByRole("button", { name: "Keep" })).not.toBeInTheDocument(),
  );
  expect(await deleteItem(user, "task-1-fork")).toBeEnabled();
  expect(screen.queryByRole("button", { name: "Delete task" })).toBeNull();
});

it("shows why a task version cannot be deleted, and Keep closes it", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError(
      "a run of this task is still queued or running; cancel it or let it finish",
      409,
    ),
  );
  const remove = vi.spyOn(customBenchmarksApi, "deleteTask");
  const user = userEvent.setup();

  renderDetail();
  await chooseRowAction(user, "task-1-fork", "Delete task…");

  expect(await screen.findByRole("alert")).toHaveTextContent("still queued or running");
  expect(screen.queryByRole("button", { name: "Delete task" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Keep" }));
  expect(await deleteItem(user, "task-1-fork")).toBeEnabled();
  expect(remove).not.toHaveBeenCalled();
});

it("names each fork's original benchmark beside the task", async () => {
  const fork = member(1);
  serve([{ ...fork, task: { ...fork.task, sourceBenchmark: "acme/suite" } }, member(2)]);
  renderDetail();

  const header = await screen.findByRole("columnheader", { name: "Benchmark" });
  const headers = within(header.closest("tr")!).getAllByRole("columnheader");
  const column = headers.indexOf(header);
  const row = screen.getByRole("link", { name: /task-1-fork/ }).closest("tr")!;
  expect(within(row).getAllByRole("cell")[column]).toHaveTextContent(/^suite$/);
  const other = screen.getByRole("link", { name: /task-2-fork/ }).closest("tr")!;
  expect(within(other).getAllByRole("cell")[column]).toHaveTextContent("—");
});

it("blocks selecting a member the API reports as unrunnable, with its reason", async () => {
  const blocked = member(1);
  serve([
    {
      ...blocked,
      task: {
        ...blocked.task,
        runReadiness: {
          runnable: false,
          admission: "needs_review",
          reason: "Not accepted yet.",
        },
      },
    },
    member(2),
  ]);

  renderDetail();
  const box = await screen.findByRole("checkbox", { name: "Select Task 1" });
  expect(box).toBeDisabled();
  expect(box).toHaveAttribute("title", "Not accepted yet.");
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeEnabled();
  await userEvent.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeChecked();
  expect(box).not.toBeChecked();
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "subset", taskIds: [member(2).task.id] },
    count: "1/2",
  });
});

it("clears the header selection on a second click when a member is not runnable", async () => {
  const blocked = member(1);
  serve([
    {
      ...blocked,
      task: {
        ...blocked.task,
        runReadiness: {
          runnable: false,
          admission: "needs_review",
          reason: "Not accepted yet.",
        },
      },
    },
    member(2),
  ]);
  const user = userEvent.setup();

  renderDetail();
  const header = await screen.findByRole("checkbox", { name: "Select every task" });
  await user.click(header);
  expect(header).toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeChecked();
  await user.click(header);
  expect(header).not.toBeChecked();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
});

const blockedReadiness = {
  runnable: false,
  admission: "needs_review",
  reason: "Not accepted yet.",
};

it("disables the header select-all when every member is not runnable", async () => {
  serve([1, 2].map((i) => ({ ...member(i), task: { ...member(i).task, runReadiness: blockedReadiness } })));

  renderDetail();
  expect(await screen.findByRole("checkbox", { name: "Select every task" })).toBeDisabled();
});

it("refuses a header select-all that would exceed the subset cap when a member is blocked", async () => {
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  members[0] = { ...members[0], task: { ...members[0].task, runReadiness: blockedReadiness } };
  serve(members);

  renderDetail();
  const header = await screen.findByRole("checkbox", { name: "Select every task" });
  expect(header).toBeDisabled();
  expect(header).toHaveAttribute("title", expect.stringContaining(`${MAX_SUBSET_TASKS}-task subset limit`));

  await userEvent.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  expect(header).toBeEnabled();
  await userEvent.click(header);
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).not.toBeChecked();
  expect(header).toBeDisabled();
});

it("drops a picked member from the launch once a refetch reports it unrunnable", async () => {
  serve([member(1), member(2), member(3)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  serve([{ ...member(1), task: { ...member(1).task, runReadiness: blockedReadiness } }, member(2), member(3)]);
  await act(() => client.invalidateQueries());

  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toEqual({
    source: { kind: "custom", id: BENCHMARK_ID },
    selection: { mode: "subset", taskIds: [member(2).task.id] },
    count: "1/3",
  });
});

it("frees a subset slot when a picked member at the 500-task cap turns unrunnable", async () => {
  const members = Array.from({ length: MAX_SUBSET_TASKS + 2 }, (_, i) => member(i + 1));
  serve(members);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  serve([
    members[0],
    members[1],
    { ...members[2], task: { ...members[2].task, runReadiness: blockedReadiness } },
    ...members.slice(3),
  ]);
  await act(() => client.invalidateQueries());

  expect(await screen.findByText("not runnable: Not accepted yet.")).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeEnabled();
}, 60000);

it("launches a custom source over the chosen tasks, and waits on an unsaved order", async () => {
  serve([member(1), member(2), member(3)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 3" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toEqual({
    source: { kind: "custom", id: BENCHMARK_ID },
    selection: { mode: "subset", taskIds: [member(1).task.id, member(3).task.id] },
    count: "2/3",
  });
  await user.click(screen.getByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    selection: { mode: "all" },
    count: "3/3",
  });

  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  expect(screen.getByTestId("launch")).not.toBeVisible();
  expect(screen.getByText("Save or discard the order before launching.")).toBeInTheDocument();
});

it("launches every task an organization's member can open as one whole run", async () => {
  serve([member(1), member(2)]);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(
    customBenchmark({ ownerId: "owner-1", taskCount: 2, canEdit: false, canShare: false, canLaunch: true }));
  renderDetail();
  await userEvent.setup().click(await screen.findByRole("checkbox", { name: "Select every task" }));
  expect(JSON.parse((await screen.findByTestId("launch")).textContent ?? "{}")).toMatchObject({
    selection: { mode: "all" },
    count: "2/2",
  });
});

it("keeps the configured launcher mounted through an order edit or an empty selection", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");

  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Discard" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(launcher).toBeVisible();
});

// Code review, PR 577: a saved order changed the table key and remounted the
// launcher, dropping the selection and every run setting.
it("keeps the launcher and selection through a saved order", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockResolvedValue(undefined);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");
  await user.click(screen.getByRole("button", { name: "Move task-1-fork down" }));
  serve([member(2), member(1)]);
  await user.click(screen.getByRole("button", { name: "Save order" }));

  await waitFor(() => expect(screen.queryByRole("button", { name: "Save order" })).toBeNull());
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
});

// Code review, PR 577: a failed member refetch unmounted the table and its launcher
// even though the cached rows were still good.
it("keeps the table and launcher when a member refetch fails, with a Retry", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(
    new Error("Custom benchmark request failed with status 503"),
  );
  await client.invalidateQueries();

  expect(await screen.findByText(/status 503/)).toBeInTheDocument();
  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
});

// Code review, PR 577: a failed benchmark refetch replaced the whole page, taking
// the table and launcher with it, though the cached detail was still good.
it("keeps the page mounted when a benchmark refetch fails, with a Retry", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  const launcher = screen.getByTestId("launch");
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(
    new Error("Custom benchmark request failed with status 502"),
  );
  await client.invalidateQueries();

  expect(await screen.findByText(/status 502/)).toBeInTheDocument();
  expect(screen.getByTestId("launch")).toBe(launcher);
  expect(screen.getByRole("checkbox", { name: "Select Task 1" })).toBeChecked();
});

// Code review, PR 577: a membership refetch re-seeded the table and silently
// dropped an unsaved reorder; Save must then meet the stale check, not dodge it.
it("keeps an unsaved order through a membership change, and saves against what it read", async () => {
  serve([member(1), member(2)]);
  const save = vi
    .spyOn(customBenchmarksApi, "setCustomBenchmarkOrder")
    .mockResolvedValue(undefined);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  serve([member(1), member(2), member(3)]);
  await client.invalidateQueries();

  expect(await screen.findByText(/members changed/i)).toBeInTheDocument();
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(save).toHaveBeenCalledWith(
    BENCHMARK_ID,
    [member(2).task.id, member(1).task.id],
    [member(1).task.id, member(2).task.id],
  );
});

// Code review, PR 577: a failed first read left an error and no way back short of
// a reload; the cached-data branches already offered Retry.
it.each([
  ["benchmark", "fetchCustomBenchmark"],
  ["members", "fetchCustomBenchmarkMembers"],
] as const)("retries a failed first %s read", async (_label, method) => {
  serve([member(1)]);
  const read = vi.spyOn(customBenchmarksApi, method);
  read.mockRejectedValueOnce(new Error("Custom benchmark request failed with status 503"));
  const user = userEvent.setup();

  renderDetail();
  expect(await screen.findByText(/status 503/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Retry" }));

  expect(await screen.findByRole("checkbox", { name: "Select Task 1" })).toBeInTheDocument();
});

// Code review, PR 577: a dirty order survived the membership emptying, so the next
// fork never reseeded the table and "Unsaved order" stuck to ids that were gone.
it("drops a dirty order once every member it held is gone", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  serve([]);
  await client.invalidateQueries();
  expect(await screen.findByText(/No tasks yet/)).toBeInTheDocument();
  serve([member(3)]);
  await client.invalidateQueries();

  await waitFor(() => expect(rowNames()).toEqual(["task-3-fork"]));
  expect(screen.queryByText(/Unsaved order/)).not.toBeInTheDocument();
});

it("rereads the repositories after an archive, so the freed one can hold a new benchmark", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockResolvedValue(undefined as never);
  const user = userEvent.setup();

  const { client } = renderDetail();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));

  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: expect.arrayContaining(["repo-sources"]) }),
    ),
  );
  expect(invalidate).toHaveBeenCalledWith({ queryKey: ["custom-benchmarks", "dev-contributor", "shared"], exact: true });
});

// Code review, PR 577: Edit opened the form while an archive was still in flight.
it("holds Edit while an archive is in flight", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));

  // The confirm replaces the menu, so Edit cannot open the form mid-archive.
  expect(screen.queryByRole("button", { name: "Benchmark actions" })).toBeNull();
  expect(screen.getByRole("button", { name: "Archive" })).toBeDisabled();
});

// Code review, PR 577: a refused order left the stale members in place, so Discard
// restored them and a retry sent the same stale check.
it("reads the members again when a saved order is refused as stale", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError(
      "the benchmark's members changed since they were read; reload before saving",
      409,
    ),
  );
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  serve([member(1), member(2), member(3)]);
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(await screen.findByText(/members changed since you began/)).toBeInTheDocument();
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  await user.click(screen.getByRole("button", { name: "Discard" }));
  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork", "task-3-fork"]);
});

// Code review, PR 577: the selection stayed editable while a launch was in flight,
// and changing it hid the outcome of runs already created for the old selection.
it("holds the selection and the order while a launch is in flight", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Move task-1-fork down" })).toBeDisabled();
});

// Code review, PR 577: removing every member left an order with no held id, which
// a refetch read as abandoned and replaced with the server's list.
it("keeps an order emptied on purpose when the members are read again", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockRejectedValue(
    new customBenchmarksApi.CustomBenchmarkRequestError(
      "the benchmark's members changed since they were read; reload before saving",
      409,
    ),
  );
  const user = userEvent.setup();

  renderDetail();
  for (const index of [1, 2]) {
    await chooseRowAction(user, `task-${index}-fork`, "Remove from benchmark");
    await user.click(screen.getByRole("button", { name: `Remove task-${index}-fork` }));
  }
  expect(rowNames()).toEqual([]);
  serve([member(1), member(2), member(3)]);
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(await screen.findByText(/members changed since you began/)).toBeInTheDocument();
  expect(rowNames()).toEqual([]);
});

// 2026-11-11: a tab switch was a router navigation, and Next reloads the whole page when the
// server answers from another build or fails, so the first switch after a deploy wiped the launcher.
it("switches tabs by rewriting the URL alone, with no router navigation", async () => {
  window.history.replaceState(null, "", "/");
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  expect(screen.getByRole("tab", { name: "Runs" })).toHaveAttribute("href", "/?view=runs");
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  expect(window.location.search).toBe("?view=runs");
  await user.click(screen.getByRole("tab", { name: /Tasks/ }));

  expect(window.location.search).toBe("");
  expect(routerReplace).not.toHaveBeenCalled();
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
});

/** A stored page row for this benchmark, as the replica delivers it. */
const storedRow = (args: Parameters<typeof pageRow>[0]) => ({ ...pageRow(args, { total: 81 }), benchmarkId: BENCHMARK_ID });

/** Opens Prompts and then Leaderboard over an unsaved Tasks order, then holds the next detail read open, so a test
 *  can start a re-check of access and look at the page while it runs. */
async function openLeaderboardOverUnsavedWork() {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const replica = pageReplica(storedRow);
  synced.zero = replica;
  serve([member(1), member(2)]);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(customBenchmark({ taskCount: 2, hasPrompts: true }));
  vi.spyOn(promptsApi, "fetchPromptListing").mockReturnValue(new Promise(() => {}));
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockImplementation(() => new Promise(() => {}));
  vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockImplementation(() => new Promise(() => {}));
  const user = userEvent.setup();
  const view = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("tab", { name: "Prompts" }));
  let answer!: { resolve: (value: customBenchmarksApi.CustomBenchmark) => void; reject: (error: Error) => void };
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark);
  detail.mockImplementation(() => new Promise((resolve, reject) => { answer = { resolve, reject }; }));
  await user.click(screen.getByRole("tab", { name: "Leaderboard" }));
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  return { user, view, replica, detail, reads: detail.mock.calls.length, answer: () => answer };
}

/** Withdraws the stored row, which moves the access boundary and starts the held detail re-read. */
async function withdrawStoredRow({ replica, detail, reads }: Awaited<ReturnType<typeof openLeaderboardOverUnsavedWork>>) {
  act(() => replica.publish(() => undefined));
  await waitFor(() => expect(detail.mock.calls.length).toBeGreaterThan(reads));
}

/** Answers the held detail re-read with the same benchmark, then waits two macrotasks, because TanStack Query
 *  notifies its subscribers from a `setTimeout(0)`. */
async function resolveHeldRead({ answer }: Awaited<ReturnType<typeof openLeaderboardOverUnsavedWork>>) {
  const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
  await act(async () => { answer().resolve(customBenchmark({ taskCount: 2, hasPrompts: true })); await tick(); await tick(); });
}

/** Records whether `text` is ever added to the document, so a flash inside one commit counts as much as a lasting line. */
function watchForText(text: string) {
  let appeared = false;
  /** Note a batch of records whose added nodes hold the text. */
  const scan = (records: MutationRecord[]) => { appeared ||= records.some((record) => Array.from(record.addedNodes).some((node) => node.textContent?.includes(text))); };
  const observer = new MutationObserver(scan);
  observer.observe(document.body, { childList: true, subtree: true });
  onTestFinished(() => observer.disconnect());
  return () => { scan(observer.takeRecords()); return appeared; };
}

/** Expects the open view, the header's actions, the benchmark's fields, the mounted Prompts view and Tasks' unsaved
 *  order to stay, and "Checking access" never to have been drawn. */
async function expectPageHeld(user: ReturnType<typeof userEvent.setup>, appeared: () => boolean) {
  expect(screen.getByRole("region", { name: "Overall leaderboard" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Benchmark actions" })).toBeInTheDocument();
  expect(screen.getByText("domain", { selector: "dt" })).toBeInTheDocument();
  expect(document.querySelector('[data-view="prompts"]')).toHaveAttribute("hidden");
  expect(screen.queryByText(/Checking access/)).not.toBeInTheDocument();
  expect(appeared()).toBe(false);
  await user.click(screen.getByRole("tab", { name: /Tasks/ }));
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  expect(screen.getByRole("button", { name: "Save order" })).toBeInTheDocument();
}

it("keeps every view and control while the Zero client is replaced", async () => {
  const opened = await openLeaderboardOverUnsavedWork();
  const appeared = watchForText("Checking access");
  // A new Zero client starts with no rows and completes once the server answers.
  const replacement = pageReplica(storedRow);
  replacement.publish(() => undefined, "unknown");
  synced.zero = replacement;
  opened.view.rerender(<CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="tasks" />);
  await waitFor(() => expect(opened.detail.mock.calls.length).toBeGreaterThan(opened.reads));
  act(() => replacement.publish(storedRow));
  await expectPageHeld(opened.user, appeared);
});

it("keeps every view and control while Zero is disconnected with a row shown, and reads no REST meanwhile", async () => {
  const opened = await openLeaderboardOverUnsavedWork();
  const appeared = watchForText("Checking access");
  act(() => opened.replica.disconnect());
  await expectPageHeld(opened.user, appeared);
  expect(opened.detail.mock.calls.length).toBe(opened.reads);
});

it("keeps every view and control while a withdrawn row's re-read is slow", async () => {
  const opened = await openLeaderboardOverUnsavedWork();
  const appeared = watchForText("Checking access");
  await withdrawStoredRow(opened);
  await expectPageHeld(opened.user, appeared);
  await resolveHeldRead(opened);
  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  expect(appeared()).toBe(false);
});

// A refusal is the only answer that takes the page away; any other failure leaves it and offers a retry.
it.each([401, 403, 404])("removes the page's content when the re-read is refused with %i", async (status) => {
  const opened = await openLeaderboardOverUnsavedWork();
  const appeared = watchForText("Checking access");
  await withdrawStoredRow(opened);
  await act(async () => { opened.answer().reject(new customBenchmarksApi.CustomBenchmarkRequestError("Benchmark not found", status)); });
  expect(await screen.findByRole("alert")).toHaveTextContent("Benchmark not found");
  expect(screen.queryByRole("table", { name: "Benchmark tasks" })).not.toBeInTheDocument();
  expect(document.querySelector('[data-view="prompts"]')).toBeNull();
  expect(screen.queryByRole("tab", { name: /Tasks/ })).not.toBeInTheDocument();
  expect(appeared()).toBe(false);
});

it("keeps the page and offers a retry when the re-read fails without a refusal", async () => {
  const opened = await openLeaderboardOverUnsavedWork();
  await withdrawStoredRow(opened);
  await act(async () => { opened.answer().reject(new customBenchmarksApi.CustomBenchmarkRequestError("Server error", 500)); });
  expect(await screen.findByRole("button", { name: "Retry" })).toBeInTheDocument();
  await expectPageHeld(opened.user, () => false);
});

it("changes nothing on screen when the re-read answers 200", async () => {
  const opened = await openLeaderboardOverUnsavedWork();
  await withdrawStoredRow(opened);
  await act(async () => {});
  // Both snapshots come from one render, so only a DOM change the re-read causes can fail this; a hand-picked
  // list of elements could miss one.
  const before = document.body.innerHTML;
  await resolveHeldRead(opened);
  expect(document.body.innerHTML).toBe(before);
});

it("shows no benchmark detail of the previous user once the signed-in user changes", async () => {
  serve([member(1)]);
  renderDetail();
  expect(await screen.findByRole("heading", { name: "Tuning set" })).toBeInTheDocument();
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockImplementation(() => new Promise(() => {}));
  act(() => identityStore.setIdentity(identityStore.PRESETS.admin));
  expect(screen.queryByRole("heading", { name: "Tuning set" })).not.toBeInTheDocument();
  expect(screen.queryByRole("table", { name: "Benchmark tasks" })).not.toBeInTheDocument();
  expect(screen.getByText("loading…")).toBeInTheDocument();
});

it("re-reads the benchmark when the boundary moves even while its last read is fresh", async () => {
  const opened = await openLeaderboardOverUnsavedWork();
  opened.view.client.setDefaultOptions({ queries: { retry: false, gcTime: 0, staleTime: Infinity } });
  await withdrawStoredRow(opened);
  expect(opened.detail.mock.calls.length).toBeGreaterThan(opened.reads);
});

/** What each view shows once its tab is open. */
const SHOWN_BY_VIEW: Record<string, () => void> = {
  Leaderboard: () => expect(screen.getByRole("region", { name: "Overall leaderboard" })).toBeInTheDocument(),
  Analyze: () => expect(screen.getByText(/refine offered/)).toBeInTheDocument(),
  Runs: () => expect(screen.getByText(/^runs for /)).toBeInTheDocument(),
  Tasks: () => expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]),
  "Run scores": () => expect(screen.getByText(/No scored runs yet/)).toBeVisible(),
  Prompts: () => expect(document.querySelector('[data-view="prompts"]')).not.toHaveAttribute("hidden"),
  "Task QA": () => expect(document.querySelector('[data-view="qa"]')).not.toHaveAttribute("hidden"),
};

it.each(Object.keys(SHOWN_BY_VIEW))("shows its %s view while access is being re-read", async (tab) => {
  vi.spyOn(roundsApi, "fetchCustomBenchmarkRounds").mockResolvedValue({ items: [], total: 0, unattributedFailures: new Map(), scoresUpdating: false, scoresStale: false });
  const opened = await openLeaderboardOverUnsavedWork();
  const appeared = watchForText("Checking access");
  await withdrawStoredRow(opened);
  await opened.user.click(screen.getByRole("tab", { name: new RegExp(`^${tab}`) }));
  if (tab === "Run scores") await readyScores();
  await waitFor(SHOWN_BY_VIEW[tab]);
  expect(appeared()).toBe(false);
});

// Code review, PR 577: the Runs tab unmounted the table, the only copy of an
// unsaved order, so coming back to Tasks lost it.
it("keeps an unsaved order across a visit to Runs", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  await user.click(screen.getByRole("tab", { name: /Tasks/ }));

  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
  expect(screen.getByRole("button", { name: "Save order" })).toBeInTheDocument();
});

// Code review, PR 577: an archive in flight held only the header, so an order save
// or a paid launch could still race it from the table below.
it("holds the table and the launcher while an archive is in flight", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(screen.getByRole("button", { name: "Move task-1-fork down" })).toBeDisabled();
  expect(screen.getByRole("checkbox", { name: "Select Task 2" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Start mocked launch" })).toBeDisabled();
});

// Code review, PR 577: every member was rendered at once, and a benchmark forked
// from a large publication holds thousands; rows now render a page at a time.
it("renders the members a page at a time, with the whole order kept", async () => {
  serve(Array.from({ length: 150 }, (_, index) => member(index + 1)));
  const user = userEvent.setup();

  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  await waitFor(() => expect(rowNames()).toHaveLength(100));
  await user.click(screen.getByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("button", { name: "Next page" }));

  expect(rowNames()).toHaveLength(50);
  expect(rowNames()[0]).toBe("task-101-fork");
  expect(screen.getByText("101–150 of 150")).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Select Task 150" })).toBeChecked();
  await user.click(screen.getByRole("button", { name: "Move task-101-fork up" }));
  await user.click(screen.getByRole("button", { name: "Previous page" }));
  expect(rowNames()[99]).toBe("task-101-fork");
});

// Code review, PR 577: an order save and a launch were pending only inside the
// table, so the header still offered Edit and Archive to race them.
it("holds Edit and Archive while an order save is in flight", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));

  expect(screen.getByRole("button", { name: "Benchmark actions" })).toBeDisabled();
});

it("holds Archive while a launch is in flight", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));

  expect(screen.getByRole("button", { name: "Benchmark actions" })).toBeDisabled();
});

// Code review, PR 577: an archived empty benchmark was told to fork into it, which
// the fork dialog and the API both refuse.
it("offers no fork hint on an archived empty benchmark", async () => {
  serve([], true);

  renderDetail();

  expect(await screen.findByText("No tasks.")).toBeInTheDocument();
  expect(screen.queryByText(/Fork tasks from/)).toBeNull();
});

// Code review, PR 577: a members refetch landing mid-save cleared the save's pending
// state, releasing the header and Save order while the PUT was still out.
it("keeps an order save pending across a members refetch", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));
  serve([member(1), member(2), member(3)]);
  await act(() => client.invalidateQueries());
  await waitFor(() => expect(screen.getByText(/members changed since you began/)).toBeInTheDocument());

  expect(screen.getByRole("button", { name: "Benchmark actions" })).toBeDisabled();
  expect(screen.getByRole("button", { name: /Sav(e|ing) order|Saving/ })).toBeDisabled();
});

// Code review, PR 577: archiving awaited a refresh that re-read every member page
// before the redirect.
it("archives without reading the members again", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockResolvedValue(
    customBenchmark({ archivedAt: "2026-10-01T12:00:00Z" }),
  );
  const user = userEvent.setup();

  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  const reads = vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));

  await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/tasks"));
  expect(vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls).toHaveLength(reads);
});

// Code review, PR 577: archiving over an unsaved order kept the old membership and
// made the benchmark read-only, silently dropping the edit.
it("holds Archive while the order has unsaved edits", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));

  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  expect(screen.getByRole("menuitem", { name: /^Archive…/ })).toBeDisabled();
  expect(screen.getByRole("menuitem", { name: "Edit" })).toBeEnabled();
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "Discard" }));
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  expect(screen.getByRole("menuitem", { name: "Archive…" })).toBeEnabled();
});

// Code review, PR 1301: Task QA starts with the band collapsed and inert, so Edit
// removed the header actions and rendered its form where nobody could reach it.
it("keeps the Edit form reachable from Task QA", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  localStorage.clear();
  serve([member(1)]);
  const user = userEvent.setup();

  renderDetail("qa");
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Edit" }));

  expect(await screen.findByRole("button", { name: "Save" })).toBeInTheDocument();
});

it("keeps the back button in the masthead on the Task QA tab (STA-291)", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  localStorage.clear();
  serve([member(1)]);

  renderDetail("qa");

  const back = await screen.findByRole("link", { name: "Back" });
  expect(back).toHaveAttribute("href", "/tasks");
  expect(back.closest(".workspace-header")).not.toBeNull();
  expect(back).toHaveClass("border", "bg-accent-dim");
});

// Code review, PR 577: run counts were read once, and then a 30 s poll reread every
// member page; members are now reread only when one of the benchmark's groups settles.
it("rereads the members when a run group settles, and not on a timer", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi
      .spyOn(runGroupsApi, "fetchRunGroups")
      .mockResolvedValue(groupPage([runGroupWith(1)]));
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const reads = () => vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
    const before = reads();

    groups.mockResolvedValue(groupPage([runGroupWith(0)]));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(reads()).toBe(before);
    await act(async () => { emitChange([`run_group:${GROUP}`]); });
    await waitFor(() => expect(reads()).toBe(before + 1));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(reads()).toBe(before + 1);
  } finally {
    vi.useRealTimers();
  }
});

it("reads the members once when the benchmark opens on groups that had already settled", async () => {
  serve([member(1)]);
  const groups = vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(groupPage([runGroupWith(0, "settled-before-open")]));
  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  await waitFor(() => expect(groups).toHaveBeenCalled());
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 20)); });
  expect(customBenchmarksApi.fetchCustomBenchmarkMembers).toHaveBeenCalledTimes(1);
});

// Code review, PR 577: settlement was inferred from a group leaving the first page,
// so a group first seen finished, or pushed off by newer ones, was missed or early.
it("rereads the members for a group first seen finished, once", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(groupPage([]));
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const reads = () => vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
    const before = reads();

    groups.mockResolvedValue(groupPage([runGroupWith(0, "finished-fast")]));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(reads()).toBe(before);
    await act(async () => { emitChange(["user_runs:dev-contributor"]); });
    await waitFor(() => expect(reads()).toBe(before + 1));
    await act(async () => { emitChange(["user_runs:dev-contributor"]); });
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(reads()).toBe(before + 1);
  } finally {
    vi.useRealTimers();
  }
});

it("follows a running group pushed off the first page until it really settles", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi
      .spyOn(runGroupsApi, "fetchRunGroups")
      .mockResolvedValue(groupPage([runGroupWith(1, "long-runner")]));
    const one = vi.spyOn(runGroupsApi, "fetchRunGroup").mockResolvedValue(runGroupWith(1, "long-runner"));
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const reads = () => vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length;
    const before = reads();

    const newer = Array.from({ length: 50 }, (_, index) => runGroupWith(1, `newer-${index}`));
    groups.mockResolvedValue(groupPage(newer));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(one).not.toHaveBeenCalled();
    await act(async () => { emitChange(["user_runs:dev-contributor"]); });
    await waitFor(() => expect(one).toHaveBeenCalled());
    expect(reads()).toBe(before);

    one.mockResolvedValue(runGroupWith(0, "long-runner"));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(reads()).toBe(before);
    await act(async () => { emitChange(["run_group:long-runner"]); });
    await waitFor(() => expect(reads()).toBe(before + 1));
  } finally {
    vi.useRealTimers();
  }
});

// Code review, PR 577: a membership change landing mid-launch rewrote the order and
// selection under the launch, so its outcome was dropped and its lock released.
it("holds a membership change until a pending launch settles", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();

  const { client } = renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("button", { name: "Start mocked launch" }));
  serve([]);
  await act(() => client.invalidateQueries());
  await waitFor(() =>
    expect(vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mock.calls.length).toBeGreaterThan(1),
  );

  expect(screen.getByRole("table", { name: "Benchmark tasks" })).toBeInTheDocument();
  expect(screen.getByRole("checkbox", { name: "Select every task" })).toBeChecked();
  expect(screen.getByRole("button", { name: "Benchmark actions" })).toBeDisabled();
});

it("holds a subset to the 500-task limit the API enforces", async () => {
  const members = Array.from({ length: 502 }, (_, index) => member(index + 1));
  serve(members);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("checkbox", { name: "Select every task" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 1" }));

  expect(screen.getByText(/500-task subset limit/)).toBeInTheDocument();
  expect(screen.getByTestId("launch")).not.toBeVisible();
  await user.click(screen.getByRole("checkbox", { name: "Select Task 2" }));
  await user.click(screen.getByRole("checkbox", { name: "Select Task 3" }));
  expect(JSON.parse(screen.getByTestId("launch").textContent ?? "{}")).toMatchObject({
    count: "499/502",
  });
  expect(screen.getByTestId("launch")).toBeVisible();
  expect(screen.getByRole("checkbox", { name: "Select Task 3" })).toBeEnabled();
});

it("reads no members when it opens on the Runs view", async () => {
  serve([member(1)]);

  renderDetail("runs");

  expect(await screen.findByText(`runs for custom ${BENCHMARK_ID}`)).toBeInTheDocument();
  expect(customBenchmarksApi.fetchCustomBenchmarkMembers).not.toHaveBeenCalled();
});

it("mounts restored Runs and its group without a Tasks read", /** Model the retained Tasks prop from a real history return. */ () => {
  serve([member(1)]);
  window.history.replaceState(null, "", "/?view=runs&group=restored-group");

  renderDetail("runs", "tasks");

  expect(screen.getByText(`runs for custom ${BENCHMARK_ID}`)).toHaveAttribute("data-group-id", "restored-group");
  expect(customBenchmarksApi.fetchCustomBenchmarkMembers).not.toHaveBeenCalled();
});

it("starts the Runs view before the benchmark detail answers", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockReturnValue(new Promise(() => undefined));

  renderDetail("runs");

  expect(await screen.findByText(`runs for custom ${BENCHMARK_ID}`)).toBeInTheDocument();
  expect(screen.queryByRole("tab", { name: "Runs" })).not.toBeInTheDocument();
});

it("keeps the same Runs view mounted when the benchmark detail answers", async () => {
  serve([member(1)]);
  let answer!: (value: customBenchmarksApi.CustomBenchmark) => void;
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockReturnValue(new Promise((resolve) => (answer = resolve)));

  renderDetail("runs");
  const runs = await screen.findByText(`runs for custom ${BENCHMARK_ID}`);
  await act(async () => { answer(customBenchmark({ taskCount: 1 })); });

  expect(await screen.findByRole("tab", { name: "Runs" })).toBeInTheDocument();
  expect(screen.getByText(`runs for custom ${BENCHMARK_ID}`)).toBe(runs);
});

it("shows no Runs view when the benchmark detail is refused", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Benchmark not found", 404));

  renderDetail("runs");

  expect(await screen.findByRole("alert")).toHaveTextContent("Benchmark not found");
  expect(screen.queryByText(/^runs for /)).not.toBeInTheDocument();
});

it("shows only the error when the benchmark detail fails with a server error", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Benchmark service failed", 500));

  renderDetail("runs");

  expect(await screen.findByRole("alert")).toHaveTextContent("Benchmark service failed");
  expect(screen.queryByText(/^runs for /)).not.toBeInTheDocument();
});

it("opens Tasks for a caller Task QA's launch switch keeps out, following a Task QA link", async () => {
  qaAccess.shown = false;
  serve([member(1)]);
  renderDetail("qa");
  expect(await screen.findByRole("table", { name: "Benchmark tasks" })).toBeVisible();
  expect(screen.queryByRole("tab", { name: "Task QA" })).not.toBeInTheDocument();
  expect(screen.getByRole("tab", { name: /Tasks/ })).toHaveAttribute("aria-selected", "true");
});

it("shows neither Tasks nor a refusal on a Task QA link while the switch's answer is pending", async () => {
  Object.assign(qaAccess, { known: false, shown: false });
  serve([member(1)]);
  renderDetail("qa");
  await screen.findByRole("tab", { name: /Tasks/ });
  expect(screen.getByRole("tab", { name: /Tasks/ })).toHaveAttribute("aria-selected", "false");
  expect(screen.queryByRole("table", { name: "Benchmark tasks" })).not.toBeInTheDocument();
  expect(screen.queryByText("Task QA opens for the owner of this benchmark.")).not.toBeInTheDocument();
});

it("gives the benchmark's owner the Task QA tab once Task QA is set to Everyone", async () => {
  serve([member(1)]);
  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  expect(screen.getByRole("tab", { name: "Task QA" })).toBeInTheDocument();
});

it("offers Refine to the owner while a conversation can start, and not once the switch shuts them out", async () => {
  serve([member(1)]);
  const { unmount } = renderDetail("analyze");
  expect(await screen.findByText("refine offered: true")).toBeInTheDocument();
  unmount();

  Object.assign(qaAccess, { closed: true });
  renderDetail("analyze");
  expect(await screen.findByText("refine offered: false")).toBeInTheDocument();
});

it("keeps Task QA from someone the benchmark is only shared with", async () => {
  serve([member(1)]);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(customBenchmark({ ownerId: "another-account", canEdit: false, canShare: false }));
  renderDetail("qa");
  expect(await screen.findByText("Task QA opens for the owner of this benchmark.")).toBeInTheDocument();
  expect(screen.queryByRole("tab", { name: "Task QA" })).not.toBeInTheDocument();
});

/** First-open task discovery must finish, including recovery, before a no-run chat captures its scope. */
it.each(["delayed", "failed"])("waits for %s benchmark members before starting Task QA", async (state) => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  localStorage.clear();
  serve([member(1)]);
  const page = { items: [member(1)], total: 1, limit: 500, offset: 0 };
  let release!: (value: typeof page) => void;
  vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mockImplementation(() => new Promise((resolve) => { release = resolve; }));
  if (state === "failed") vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mockRejectedValueOnce(new Error("Member discovery failed"));
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: [] });
  let session: taskQaApi.QaSession = { session_id: "qa-session", title: "Task QA",
    context: { task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: [] },
    context_revision: 1, status: "idle", model: "codex", error: null, turns: [], proposals: [], cursor: 0, artifacts: [] };
  vi.spyOn(taskQaApi, "qaRequest").mockImplementation(async (path, method, body) => {
    if (path.startsWith("/sessions?") && method === "GET") return { items: [] };
    if (path === "/sessions" && method === "POST") session = { ...session, context: (body as { context: taskQaApi.QaContext }).context };
    if (path.endsWith("/prompts") || path.includes("/refinements?") || path.endsWith("/refinement-targets")) return [];
    if (path.endsWith("/evidence-choices")) return { groups: [], executions: [] };
    return session;
  });
  vi.spyOn(taskQaApi, "qaStream").mockImplementation((_id, _cursor, _event, connected) => { connected(true); return vi.fn(); });
  const user = userEvent.setup();
  renderDetail("qa");
  const start = await screen.findByRole("button", { name: "Start conversation" });
  try {
    expect(start).toBeDisabled();
    if (state === "failed") {
      expect(await screen.findByRole("alert")).toHaveTextContent("Could not load benchmark tasks: Member discovery failed");
      await user.click(start);
      expect(vi.mocked(taskQaApi.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
      await user.click(screen.getByRole("button", { name: "Retry benchmark tasks" }));
      await waitFor(() => expect(customBenchmarksApi.fetchCustomBenchmarkMembers).toHaveBeenCalledTimes(2));
      expect(start).toBeDisabled();
    }
    expect(screen.getByText("Loading benchmark tasks…")).toBeInTheDocument();
    await user.click(start);
    expect(vi.mocked(taskQaApi.qaRequest).mock.calls.some(([path, method]) => path === "/sessions" && method === "POST")).toBe(false);
  } finally {
    await act(async () => { release(page); });
  }
  await waitFor(() => expect(start).toBeEnabled());
  await user.click(start);
  await waitFor(() => expect(taskQaApi.qaRequest).toHaveBeenCalledWith("/sessions", "POST", expect.objectContaining({
    context: expect.objectContaining({ task_ids: [member(1).task.id] }),
  })));
});

it.each(["runs", "prompts"] as const)("loads Task QA evidence lazily from a %s deep link", async (view) => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  localStorage.clear();
  Object.defineProperty(HTMLElement.prototype, "scrollTo", {
    value: vi.fn(),
    configurable: true,
  });
  serve([member(1)]);
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: [] });
  let session: taskQaApi.QaSession = {
    session_id: "qa-session",
    title: "Task QA",
    context: { task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: [] },
    context_revision: 1,
    status: "idle",
    model: "codex",
    error: null,
    turns: [],
    proposals: [],
    cursor: 0,
    artifacts: [],
  };
  vi.spyOn(taskQaApi, "qaRequest").mockImplementation(async (path, method, body) => {
    if (path.endsWith("/evidence-choices")) return { groups: [], executions: [] };
    if (path.startsWith("/sessions?") && method === "GET") return { items: [] };
    if (path.endsWith("/prompts"))
      return session.context.task_ids.length ? [{ path: "instruction.md" }] : [];
    if (path.includes("/refinements?") || path.endsWith("/refinement-targets")) return [];
    if (path === "/sessions" && method === "POST") {
      session = { ...session, context: (body as { context: taskQaApi.QaContext }).context };
    }
    if (path.endsWith("/context") && method === "PUT") {
      session = { ...session, context: (body as { context: taskQaApi.QaContext }).context, context_revision: session.context_revision + 1 };
    }
    return session;
  });
  vi.spyOn(taskQaApi, "qaStream").mockImplementation((_id, _cursor, _event, connected) => {
    connected(true);
    return vi.fn();
  });
  const user = userEvent.setup();
  renderDetail(view);
  const open = await screen.findByRole("tab", { name: "Task QA" });
  expect(open).toHaveAttribute("data-docs-follow-target", "task-qa");
  expect(customBenchmarksApi.fetchCustomBenchmarkMembers).not.toHaveBeenCalled();

  await user.click(open);
  expect(open).toHaveAttribute("aria-selected", "true");
  expect(screen.queryByRole("button", { name: "Task QA" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Close Task QA" })).not.toBeInTheDocument();
  expect(window.location.search).toBe("?view=qa");
  expect(routerReplace).not.toHaveBeenCalled();
  const start = await screen.findByRole("button", { name: "Start conversation" });
  await waitFor(() => expect(start).toBeEnabled());
  await user.click(start);
  await user.click(await screen.findByRole("button", { name: "Hide selectors" }));
  await user.click(screen.getByRole("button", { name: "Show selection" }));
  const selectors = screen.getByRole("complementary", { name: "Task QA controls" });
  await user.click(within(selectors).getByText("Tasks (1 selected)"));
  await user.click(await within(selectors).findByRole("checkbox", { name: "Task 1" }));
  expect(customBenchmarksApi.fetchCustomBenchmarkMembers).toHaveBeenCalledTimes(1);
  await user.click(within(selectors).getByRole("button", { name: "Apply selection" }));
  const summary = screen.getByRole("region", { name: "Attached evidence" });
  await within(summary).findByText("0 runs · 0 tasks · 0 reports");
  await user.click(within(selectors).getByRole("checkbox", { name: "Task 1" }));
  await user.click(within(selectors).getByRole("button", { name: "Apply selection" }));
  await within(summary).findByText("0 runs · 1 task · 0 reports");
  await user.click(screen.getByRole("button", { name: "Hide selectors" }));
  expect(within(screen.getByRole("region", { name: "Attached evidence" })).getByText("0 runs · 1 task · 0 reports")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Show selection" }));
  await user.click(within(selectors).getByText("Prompt proposal access (0 files)"));
  expect(await within(selectors).findByRole("checkbox", { name: "instruction.md" })).toBeVisible();
  localStorage.clear();
});

it("follows a same-page link to the Runs view and a group", async () => {
  serve([member(1)]);

  const { rerender } = renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  rerender(
    <CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="runs" initialGroupId="g1" />,
  );

  expect(await screen.findByText(`runs for custom ${BENCHMARK_ID}`)).toHaveAttribute("data-group-id", "g1");
});

// Code review, PR 577: a tab's own URL update reached the page as new search
// params, and the view-keyed page remounted, dropping the unsaved order anyway.
it("keeps an unsaved order when the tab's URL update comes back as props", async () => {
  serve([member(1), member(2)]);
  const user = userEvent.setup();
  const { rerender } = renderDetail();
  routerReplace.mockImplementation((href: string) => {
    const url = new URL(href, "http://localhost");
    rerender(
      <CustomBenchmarkDetail
        benchmarkId={BENCHMARK_ID}
        initialView={url.searchParams.get("view") === "runs" ? "runs" : "tasks"}
        initialGroupId={url.searchParams.get("group") ?? undefined}
      />,
    );
  });

  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  await user.click(screen.getByRole("tab", { name: /Tasks/ }));

  expect(rowNames()).toEqual(["task-2-fork", "task-1-fork"]);
});

it("tells an empty benchmark how to fill it and offers no launch", async () => {
  serve([]);

  renderDetail();

  expect(await screen.findByText(/No tasks yet\. Fork tasks from a/)).toBeInTheDocument();
  expect(screen.queryByRole("table")).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Launch benchmark" })).not.toBeInTheDocument();
});

// Review (PR 890): task delete is the owner's alone, so an admin on another's benchmark gets none.
it("offers an admin no Delete task on another owner's benchmark", async () => {
  identityStore.setIdentity(identityStore.PRESETS.admin);
  serve([member(1)]);
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Actions for task-1-fork" }));

  expect(screen.getByRole("menuitem", { name: "Remove from benchmark" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "Delete task…" })).toBeNull();
});

// Review (PR 890): moves and launches stayed live while a benchmark delete purged runs.
it("holds the member table while a benchmark delete is in flight", async () => {
  serve([member(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue({
    preview_token: "token",
    expires_at: "2099-10-12T12:10:00Z",
    deletable: 1,
    later: 0,
    still_running: 0,
    held_back: 0,
    last_activity_at: "2026-10-12T12:00:00Z",
  });
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  await chooseHeader(user, "Delete…");
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  expect(screen.getByRole("button", { name: "Move task-1-fork down" })).toBeDisabled();
});

// Review (delete menus): a failed archive's message hid a later delete failure.
it("shows the latest header failure, not an older one", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockRejectedValue(new Error("Archive failed: busy"));
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockRejectedValue(
    new Error("Delete preview failed: busy"),
  );
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));
  expect(await screen.findByText("Archive failed: busy")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Keep" }));
  await chooseHeader(user, "Delete…");

  expect(await screen.findByText("Delete preview failed: busy")).toBeInTheDocument();
  expect(screen.queryByText("Archive failed: busy")).toBeNull();
});

it("shows an archived benchmark read-only, with its runs", async () => {
  serve([member(1)], true);
  const user = userEvent.setup();

  renderDetail();

  expect(await screen.findByRole("status")).toHaveTextContent("Archived.");
  await screen.findByRole("table", { name: "Benchmark tasks" });
  for (const name of [/Move/, /Remove/]) {
    expect(screen.queryByRole("button", { name })).not.toBeInTheDocument();
  }
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  // Review (delete menus): Edit and Archive moved into the header menu, so they are checked there.
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  expect(screen.getAllByRole("menuitem").map((item) => item.textContent)).toEqual(["Share…", "Delete…"]);
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("tab", { name: "Runs" }));
  expect(screen.getByText(`runs for custom ${BENCHMARK_ID}`)).toBeInTheDocument();
});

it("archives after confirming and returns to My tasks", async () => {
  serve([member(1)]);
  const archive = vi
    .spyOn(customBenchmarksApi, "archiveCustomBenchmark")
    .mockResolvedValue(customBenchmark({ archivedAt: "2026-09-30T13:00:00Z" }));
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(archive).toHaveBeenCalledWith(BENCHMARK_ID);
  expect(routerPush).toHaveBeenCalledWith("/tasks");
});

// Code review, PR 577: an archive that finished after the reader left still pulled
// them back to My tasks.
it("drops the archive redirect once the page unmounts", async () => {
  serve([member(1)]);
  let finish: (benchmark: ReturnType<typeof customBenchmark>) => void = () => undefined;
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(
    new Promise((resolve) => {
      finish = resolve;
    }),
  );
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));
  cleanup();
  finish(customBenchmark({ archivedAt: "2026-09-30T13:00:00Z" }));
  await new Promise((resolve) => setTimeout(resolve, 0));

  expect(routerPush).not.toHaveBeenCalled();
});

// Code review, PR 577: Keep hid the confirmation while the archive went on.
it("holds Keep while an archive is in flight", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "archiveCustomBenchmark").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Archive…");
  await user.click(screen.getByRole("button", { name: "Archive" }));

  expect(screen.getByRole("button", { name: "Keep" })).toBeDisabled();
});

// Code review, PR 577: an edit made while the save was in flight was lost on refetch.
it("locks move and the row menus while the order is saving", async () => {
  serve([member(1), member(2), member(3)]);
  vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));

  for (const name of [/^Move task-/, /^Actions for task-/]) {
    for (const control of screen.getAllByRole("button", { name })) {
      expect(control).toBeDisabled();
    }
  }
});

it("edits the fields with the shared form", async () => {
  serve([member(1)]);
  const update = vi
    .spyOn(customBenchmarksApi, "updateCustomBenchmark")
    .mockResolvedValue(customBenchmark({ name: "Renamed" }));
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Edit");
  const form = screen.getByRole("region", { name: "Edit benchmark" });
  const name = within(form).getByRole("textbox", { name: "name" });
  await user.clear(name);
  await user.type(name, "Renamed");
  await within(form).findByRole("list", { name: "Domain selections" });
  await user.click(within(form).getByRole("button", { name: "Save" }));

  expect(update).toHaveBeenCalledWith(
    BENCHMARK_ID,
    expect.objectContaining({ name: "Renamed", domainKeys: ["software_computing"] }),
  );
});

it("says so when the benchmark is not the caller's", async () => {
  const missing = new customBenchmarksApi.CustomBenchmarkRequestError(
    `no custom benchmark ${BENCHMARK_ID}`,
    404,
  );
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(missing);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarkMembers").mockRejectedValue(missing);

  renderDetail();

  expect(await screen.findByRole("alert")).toHaveTextContent(
    `no custom benchmark ${BENCHMARK_ID}`,
  );
});

/** Opens the header's ⋯ menu and picks *action*. */
async function chooseHeader(user: ReturnType<typeof userEvent.setup>, action: string) {
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(screen.getByRole("menuitem", { name: action }));
}

/** Opens a member row's `⋯` menu and picks one of its actions. */
async function chooseRowAction(user: ReturnType<typeof userEvent.setup>, task: string, action: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${task}` }));
  await user.click(screen.getByRole("menuitem", { name: action }));
}

/** The row's "Delete task…" item, with the menu left open to read it. */
async function deleteItem(user: ReturnType<typeof userEvent.setup>, task: string) {
  await user.click(await screen.findByRole("button", { name: `Actions for ${task}` }));
  return screen.getByRole("menuitem", { name: "Delete task…" });
}

/** A finished graded run of a member task, as the runs API returns it. */
function gradedRun(taskId: string): Run {
  return {
    jobId: "3990fc52-2a51-4a02-9a8a-0b4f4f3e2c10",
    taskId,
    taskName: "task-1-fork",
    taskVersion: null,
    org: "dev-contributor",
    dataset: null,
    agent: "codex",
    model: "openai/gpt-5.5",
    status: "succeeded",
    cancelRequestedAt: null,
    reward: 0.75,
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
    submittedBy: "dev-contributor",
    trialIds: ["9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f"],
  };
}

it("expands a member's graded runs into the completed runs table", async () => {
  const first = { ...member(1), runCount: 2, gradedTrialCount: 2 };
  serve([first, member(2)]);
  const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[first.task.id, {
    items: [gradedRun(first.task.id)],
    ...NO_RUN_TOTALS, hasMore: false,
    limit: 20,
    offset: 0,
  }]]));
  const user = userEvent.setup();

  renderDetail();
  expect(await screen.findByLabelText("0 graded trials")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "0 graded trials" })).toBeNull();
  expect(screen.queryByRole("button", { name: "History" })).toBeNull();
  await user.click(await screen.findByRole("button", { name: "2 graded trials" }));

  const table = await screen.findByRole("table", { name: "Graded runs" });
  expect(within(table).getByRole("link", { name: "View run" })).toHaveAttribute(
    "href",
    "/trials/9f1c1f70-1d3f-4a52-9a1e-1b0a0c0d0e0f",
  );
  expect(within(table).getByText("0.75")).toBeInTheDocument();
  expect(batch).toHaveBeenCalledWith(
    [first.task.id], 20, expect.anything(), 0,
  );
  await user.click(screen.getByRole("button", { name: "2 graded trials" }));
  expect(screen.queryByRole("table", { name: "Graded runs" })).not.toBeInTheDocument();
});

it("lists the runs of every version of a member, each marked with its version", async () => {
  const first = { ...member(1), runCount: 2, gradedTrialCount: 2 };
  serve([first, member(2)]);
  const earlier = {
    ...gradedRun("0b5e8d1c-7a2f-4c3b-9d6e-5f4a3b2c1d0e"),
    jobId: "7c2d9e41-5b3a-4f6c-8d1e-2a9b8c7d6e5f",
    taskVersion: 1,
    trialIds: ["4e3d2c1b-0a9f-4e8d-9c7b-6a5f4e3d2c1b"],
  };
  const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(new Map([[first.task.id, {
    items: [{ ...gradedRun(first.task.id), taskVersion: 2 }, earlier],
    ...NO_RUN_TOTALS, hasMore: false,
    limit: 20,
    offset: 0,
  }]]));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "2 graded trials" }));

  const table = await screen.findByRole("table", { name: "Graded runs" });
  expect(within(table).getByRole("columnheader", { name: "Version" })).toBeInTheDocument();
  expect(within(table).getByText("v2")).toBeInTheDocument();
  // The principal: a row pinned to v1 marked "this version" beside newer runs read as wrong.
  expect(within(table).queryByText(/this version/)).not.toBeInTheDocument();
  expect(within(table).getByText("v1")).toBeInTheDocument();
  expect(batch).toHaveBeenCalledWith(
    [first.task.id], 20, expect.anything(), 0,
  );
});

it("keeps asking for every version on later pages", async () => {
  const first = { ...member(1), runCount: 25, gradedTrialCount: 25 };
  serve([first, member(2)]);
  const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (_taskIds, _limit, _signal, offset = 0) => new Map([[first.task.id, {
    items: [{ ...gradedRun(first.task.id), taskVersion: 2 }],
    ...NO_RUN_TOTALS, hasMore: offset === 0,
    limit: 20,
    offset,
  }]]));
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "25 graded trials" }));
  fireEvent.scroll(await screen.findByRole("region", { name: /Graded runs for task/ }));

  await waitFor(() =>
    expect(batch).toHaveBeenCalledWith(
      [first.task.id], 20, expect.anything(), 20,
    ),
  );
});

/** Custom batch expansion uses trial counts without substituting job counts. */
it("opens a visible run from an unknown graded count without reporting zero", async () => {
  const item = { ...member(1), runCount: 1, gradedTrialCount: undefined };
  serve([item]);
  vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(
    new Map([[item.task.id, { items: [gradedRun(item.task.id)], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 }]]),
  );
  renderDetail();
  const toggle = await screen.findByRole("button", { name: "Runs, graded trial count unknown" });
  expect(toggle).toHaveTextContent(/^—$/);
  await userEvent.setup().click(toggle);
  expect(await screen.findByRole("table", { name: "Graded runs" })).toBeVisible();
});

it("batches custom trial counts independently of zero or unknown job counts", async () => {
  const first = { ...member(1), runCount: 0, gradedTrialCount: 5 };
  serve([first, { ...member(2), runCount: 7, gradedTrialCount: 0 }, { ...member(3), runCount: 7, gradedTrialCount: undefined }]);
  const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(
    new Map([[first.task.id, { items: [gradedRun(first.task.id)], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 }]]),
  );
  const user = userEvent.setup();
  renderDetail();
  expect(await screen.findByRole("button", { name: "5 graded trials" })).toBeInTheDocument();
  expect(screen.getByLabelText("0 graded trials")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "History" })).toBeNull();
  expect(screen.getByRole("button", { name: "0 graded trials" })).toHaveTextContent(/^0$/);
  await user.click(screen.getByRole("button", { name: "Show all graded runs" }));
  await waitFor(() => expect(batch).toHaveBeenCalledWith([first.task.id], 20, expect.anything(), 0));
  expect(screen.getAllByRole("table", { name: "Graded runs" })).toHaveLength(1);
  expect(screen.getAllByRole("columnheader", { name: "Graded trials" })).toHaveLength(1);
  expect(screen.getAllByRole("columnheader", { name: "Trials" })).toHaveLength(1);
});

it.each(["manual", "bulk"])("skips another contributor's private history on %s expansion", /** Keep every graded table. */ async (mode) => {
  const viewer = identityStore.PRESETS.contributor.userId;
  const members = [identityStore.PRESETS.admin.userId, viewer, undefined].map(
    /** The benchmark owner can own some, none or all of its task versions. */
    (contributorId, index) => {
      const item = member(index + 1);
      return { ...item, task: { ...item.task, contributorId }, runCount: 1, gradedTrialCount: index + 1 };
    },
  );
  serve(members);
  const imported = vi.spyOn(runsApi, "fetchImportedAttempts").mockResolvedValue([]);
  vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (ids) =>
    new Map(ids.map((id) => [id, { items: [gradedRun(id)], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 }])));
  const user = userEvent.setup();
  renderDetail();

  if (mode === "manual") await user.click(await screen.findByRole("button", { name: "1 graded trial" }));
  await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));
  await waitFor(() => expect(screen.getAllByRole("table", { name: "Graded runs" })).toHaveLength(3));
  await readyScores();
  await waitFor(() => expect(imported).toHaveBeenCalledWith(members[2]!.task.id, expect.any(AbortSignal)));
  expect(imported).toHaveBeenCalledWith(members[1]!.task.id, expect.any(AbortSignal));
  expect(imported).not.toHaveBeenCalledWith(members[0]!.task.id, expect.anything());
});

it("shows every graded task's runs from one read", async () => {
  const first = { ...member(1), runCount: 2, gradedTrialCount: 2 };
  serve([first, member(2)]);
  const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockResolvedValue(
    new Map([[first.task.id, { items: [gradedRun(first.task.id)], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 }]]),
  );
  const user = userEvent.setup();

  renderDetail();
  await user.click(await screen.findByRole("button", { name: "Show all graded runs" }));

  expect(await screen.findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  expect(batch).toHaveBeenCalledWith([first.task.id], 20, expect.anything(), 0);
});

it("demand-loads Show all graded runs on custom pages while manual expansion stays eager", async () => {
  const observed: { target: Element; callback: IntersectionObserverCallback }[] = [];
  vi.stubGlobal("IntersectionObserver", class {
    private readonly callback: IntersectionObserverCallback;
    /** Capture the observer callback without firing automatically. */
    constructor(callback: IntersectionObserverCallback) { this.callback = callback; }
    /** Track each deferred expansion element for manual intersection. */
    observe(target: Element) { observed.push({ target, callback: this.callback }); }
    /** No native observer survives this mock. */
    disconnect() {}
  });
  const first = { ...member(1), runCount: 2, gradedTrialCount: 2 };
  const second = { ...member(2), runCount: 3, gradedTrialCount: 3 };
  serve([first, second]);
  const batch = vi.spyOn(runsApi, "fetchTaskRunBatch").mockImplementation(async (taskIds) =>
    new Map(taskIds.map((id) => [id, { items: [gradedRun(id)], ...NO_RUN_TOTALS, hasMore: false, limit: 20, offset: 0 }])));
  const user = userEvent.setup();

  renderDetail();
  // Manual click on member 1 loads immediately without waiting for intersection.
  await user.click(await screen.findByRole("button", { name: "2 graded trials" }));
  expect(await screen.findByRole("table", { name: "Graded runs" })).toBeInTheDocument();
  expect(batch).toHaveBeenCalledWith([first.task.id], 20, expect.anything(), 0);

  // Show all defers member 2 until its expansion intersects the viewport.
  await user.click(screen.getByRole("button", { name: "Show all graded runs" }));
  expect(observed).toHaveLength(1);
  expect(batch).toHaveBeenCalledTimes(1);

  act(() => {
    observed[0]!.callback(
      [{ isIntersecting: true, target: observed[0]!.target } as IntersectionObserverEntry],
      {} as IntersectionObserver,
    );
  });
  await waitFor(() => expect(screen.getAllByRole("table", { name: "Graded runs" })).toHaveLength(2));
  expect(batch).toHaveBeenLastCalledWith([second.task.id], 20, expect.anything(), 0);
});

it("shows a Run scores tab that reads the rounds and mirrors ?view=scores", async () => {
  serve([member(1)]);
  vi.spyOn(roundsApi, "fetchCustomBenchmarkRounds").mockResolvedValue({
    items: [],
    total: 0,
    unattributedFailures: new Map(),
    scoresUpdating: false,
    scoresStale: false,
  });
  const user = userEvent.setup();
  renderDetail();

  await user.click(await screen.findByRole("tab", { name: "Run scores" }));
  await readyScores();

  expect(await screen.findByText(/No scored runs yet/)).toBeVisible();
  expect(window.location.search).toBe("?view=scores");
  expect(routerReplace).not.toHaveBeenCalled();
  expect(roundsApi.fetchCustomBenchmarkRounds).toHaveBeenCalledWith(
    BENCHMARK_ID,
    expect.anything(),
  );
});

it("opens on the Run scores tab when the URL asks for it", async () => {
  serve([member(1)]);
  vi.spyOn(roundsApi, "fetchCustomBenchmarkRounds").mockResolvedValue({
    items: [],
    total: 0,
    unattributedFailures: new Map(),
    scoresUpdating: false,
    scoresStale: false,
  });

  renderDetail("scores");
  await screen.findByRole("tab", { name: "Run scores" });
  await readyScores();

  expect(await screen.findByText(/No scored runs yet/)).toBeVisible();
  expect(screen.getByRole("tab", { name: "Run scores" })).toHaveAttribute(
    "aria-selected",
    "true",
  );
});

it("shows a Prompts tab when the benchmark read says the caller can open it", async () => {
  serve([member(1)]);
  // An admin on another owner's benchmark has no repository source of their own.
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(customBenchmark({ hasPrompts: true }));
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  const listing = vi
    .spyOn(promptsApi, "fetchPromptListing")
    .mockReturnValue(new Promise(() => {}));
  const user = userEvent.setup();
  renderDetail();

  await user.click(await screen.findByRole("tab", { name: "Prompts" }));

  expect(window.location.search).toBe("?view=prompts");
  expect(routerReplace).not.toHaveBeenCalled();
  expect(listing).toHaveBeenCalledWith(BENCHMARK_ID, expect.anything());

  // Leaving the tab hides the workspace rather than unmounting it, so unsaved editor
  // text survives a look at Tasks.
  await user.click(screen.getByRole("tab", { name: /^Tasks/ }));
  const kept = document.querySelector('[data-view="prompts"]');
  expect(kept).not.toBeNull();
  expect(kept).toHaveAttribute("hidden");
});

it("leaves the tab that replaces a kept-mounted Prompts workspace to time itself", async () => {
  visitFresh(`/benchmarks/custom/${BENCHMARK_ID}?view=tasks`);
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(customBenchmark({ hasPrompts: true }));
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.spyOn(promptsApi, "fetchPromptListing").mockResolvedValue({ picked: false, pullRequest: null, fullName: "acme/prompts", commit: "abc1234", skills: [], files: [], roots: { skills: [], files: [] }, unlisted: [], tasks: [], view: { openPaths: [], selectedTaskIds: [], saved: false } });
  let scores!: (rounds: Awaited<ReturnType<typeof roundsApi.fetchCustomBenchmarkRounds>>) => void;
  vi.spyOn(roundsApi, "fetchCustomBenchmarkRounds").mockReturnValue(new Promise((resolve) => { scores = resolve; }));
  const user = userEvent.setup();
  renderDetail();

  await user.click(await screen.findByRole("tab", { name: "Prompts" }));
  await waitFor(() => expect(loads().map((load) => load.view)).toEqual(["tasks", "prompts"]));
  await user.click(screen.getByRole("tab", { name: "Run scores" }));
  await readyScores();
  await act(async () => { await Promise.resolve(); });
  expect(loads().map((load) => load.view)).toEqual(["tasks", "prompts"]);

  await act(async () => { scores({ items: [], total: 0, unattributedFailures: new Map(), scoresUpdating: false, scoresStale: false }); });
  await waitFor(() => expect(loads().map((load) => load.view)).toEqual(["tasks", "prompts", "scores"]));
});

it("has no Prompts tab without a repository", async () => {
  serve([member(1)]);
  renderDetail();

  await screen.findByRole("tab", { name: "Run scores" });
  expect(screen.queryByRole("tab", { name: "Prompts" })).not.toBeInTheDocument();
});

/** A delete preview as the API returns it, with `overrides` applied. */
const deletionPreview = (overrides: Partial<customBenchmarksApi.BenchmarkDeletionPreview> = {}) => ({
  preview_token: "token",
  expires_at: "2099-10-12T12:10:00Z",
  deletable: 3,
  later: 0,
  still_running: 0,
  held_back: 0,
  last_activity_at: "2026-10-12T12:00:00Z",
  ...overrides,
});

it("deletes the benchmark with its runs after naming how many go", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(deletionPreview());
  const remove = vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: ["a", "b", "c"],
    failed_job_ids: [],
    remaining: 0,
    outcome: "deleted" as const,
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  expect(await screen.findByText(/Delete it and 3 runs/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Delete" }));

  expect(remove).toHaveBeenCalledWith(expect.any(String), "token");
  await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/tasks"));
});

it("says how many runs remain when some were still running", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(
    deletionPreview({ deletable: 2, still_running: 1 }),
  );
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: ["a", "b"],
    failed_job_ids: [],
    remaining: 1,
    outcome: "archived" as const,
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  expect(await screen.findByText(/1 still running/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Delete" }));

  expect(await screen.findByText(/1 run still to remove/)).toBeInTheDocument();
  expect(routerPush).not.toHaveBeenCalled();
});

// Browser check, 2026-10-12: the page waited on rereading the benchmark it had just
// deleted, a read that no longer answers, so it never left.
it("leaves the page at once even though the deleted benchmark no longer reads", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(deletionPreview());
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: [],
    failed_job_ids: [],
    remaining: 0,
    outcome: "deleted" as const,
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockReturnValue(new Promise(() => {}));
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  await waitFor(() => expect(routerPush).toHaveBeenCalledWith("/tasks"));
});

it("names runs past the cap that a later delete takes", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(
    deletionPreview({ deletable: 200, later: 150 }),
  );
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");

  expect(await screen.findByText(/Delete it and 200 runs; 150 more in a later delete/)).toBeInTheDocument();
});

it("says the benchmark was kept when it stopped being deletable mid-delete", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(deletionPreview());
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: ["a"],
    failed_job_ids: [],
    remaining: 0,
    outcome: "kept",
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  expect(await screen.findByText(/changed meanwhile and was kept/)).toBeInTheDocument();
  expect(screen.queryByText(/still to remove/)).toBeNull();
  expect(routerPush).not.toHaveBeenCalled();
});

it("drops a refused confirm's spent token so the next click previews again", async () => {
  serve([member(1)]);
  const preview = vi
    .spyOn(customBenchmarksApi, "previewBenchmarkDeletion")
    .mockResolvedValue(deletionPreview());
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockRejectedValue(
    new Error("deletion preview expired; preview again"),
  );
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  await chooseHeader(user, "Delete…");
  expect(preview).toHaveBeenCalledTimes(2);
});

it("says another delete can run now when the cap left finished runs behind", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(
    deletionPreview({ deletable: 200, later: 50 }),
  );
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: [],
    failed_job_ids: [],
    remaining: 50,
    outcome: "archived",
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  expect(await screen.findByText(/Delete again now for the next batch/)).toBeInTheDocument();
  expect(screen.queryByText(/once they finish/)).toBeNull();
});

it("names another user's run among what can hold a delete back", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(
    deletionPreview({ deletable: 1, held_back: 1 }),
  );
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: ["a"],
    failed_job_ids: [],
    remaining: 1,
    outcome: "archived",
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  expect(await screen.findByText(/another user's run/)).toBeInTheDocument();
});

it("says the delete failed for runs whose cleanup failed", async () => {
  serve([member(1)]);
  vi.spyOn(customBenchmarksApi, "previewBenchmarkDeletion").mockResolvedValue(deletionPreview());
  vi.spyOn(customBenchmarksApi, "deleteCustomBenchmark").mockResolvedValue({
    deleted_job_ids: ["a", "b"],
    failed_job_ids: ["c"],
    remaining: 1,
    outcome: "archived",
  });
  const user = userEvent.setup();

  renderDetail();
  await chooseHeader(user, "Delete…");
  await user.click(await screen.findByRole("button", { name: "Delete" }));

  expect(await screen.findByText(/1 run failed to delete; Delete again to retry/)).toBeInTheDocument();
  expect(screen.queryByText(/held back/)).toBeNull();
});


// Test titles document these callbacks, matching surrounding tests; repeated prose adds no contract.
it("loads Leaderboard lazily right after Tasks and mirrors its tab in the URL", async () => {
  serve([member(1)]);
  identityStore.setIdentity(identityStore.PRESETS.admin);
  const fetchLeaderboard = vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue({
    items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
  });
  renderDetail();
  const tab = await screen.findByRole("tab", { name: "Leaderboard" });
  const tabs = screen.getAllByRole("tab").map((item) => item.textContent);
  expect(tabs[0]).toMatch(/^Tasks/);
  expect(tabs[1]).toBe("Leaderboard");
  expect(fetchLeaderboard).not.toHaveBeenCalled();
  await userEvent.setup().click(tab);
  await readyDefinitions(identityStore.PRESETS.admin.userId);
  expect(await screen.findByText(/No configuration has completed/)).toBeVisible();
  expect(window.location.search).toBe("?view=leaderboard");
  expect(routerReplace).not.toHaveBeenCalled();
});

it("opens the Leaderboard deep link for a benchmark owner", async () => {
  serve([member(1)]);
  vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue({
    items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
  });
  renderDetail("leaderboard");
  await readyDefinitions();
  expect(await screen.findByText(/No configuration has completed/)).toBeVisible();
  expect(screen.getByRole("tab", { name: "Leaderboard" })).toHaveAttribute("aria-selected", "true");
});

// Review finding (file size) shown invalid: no repository rule sets a test file size
// limit, and the Code rules forbid inventing one.
it.each([false, true])("keeps drafts only while the refreshed share allows editing (canEdit=%s)", /** Retain local edits through an Edit reread and discard them when the reader moves to View. */ async (canEdit) => {
  serve([member(1), member(2)]);
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 2, canEdit: true, canShare: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  const user = userEvent.setup();
  const { client } = renderDetail("tasks");
  await chooseRowAction(user, "task-1-fork", "Remove from benchmark");
  await user.click(screen.getByRole("button", { name: "Remove task-1-fork" }));
  await chooseHeader(user, "Edit");
  const region = { name: "Edit benchmark" };
  const input = within(screen.getByRole("region", region)).getByRole("textbox", { name: "name" });
  await user.clear(input);
  await user.type(input, "Unsaved rename");
  expect(rowNames()).toEqual(["task-2-fork"]);
  expect(input).toHaveValue("Unsaved rename");
  await waitFor(/** Settle the first detail and member reads. */ () => expect(client.isFetching()).toBe(0));
  const savedName = "Saved after share refresh";
  detail.mockResolvedValue({ ...editable, name: savedName, canEdit });
  const subject = `comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`;

  await act(/** Deliver the refreshed shared detail notice. */ async () => { emitChange([subject]); });
  expect(await screen.findByRole("heading", { name: savedName })).toBeVisible();

  const warning = "Your access changed to View. Any unsaved benchmark edits were discarded.";
  if (canEdit) {
    expect(rowNames()).toEqual(["task-2-fork"]);
    expect(input).toHaveValue("Unsaved rename");
    expect(screen.getByRole("button", { name: "Save order" })).toBeEnabled();
    expect(screen.queryByText(warning)).not.toBeInTheDocument();
  } else {
    expect.soft(rowNames(), "DOWNGRADE_SAVED_MEMBERS").toEqual(["task-1-fork", "task-2-fork"]);
    expect.soft(screen.queryByRole("region", region), "DOWNGRADE_CLOSED_FIELD_FORM").not.toBeInTheDocument();
    expect.soft(screen.queryByText(warning)).toHaveAttribute("role", "status");
    expect(screen.queryByRole("button", { name: "Save order" })).not.toBeInTheDocument();
  }
});

it("removes a dropped task after a membership notice for a View recipient", /** The saved member rows follow the recipient's notice even when View is unchanged. */ async () => {
  const kept = { ...member(2), ordinal: 0 };
  serve([member(1), member(2)]);
  const granted = customBenchmark({ ownerId: "another-account", taskCount: 2, canEdit: false, canShare: false, canLaunch: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(granted);
  const { client } = renderDetail("tasks");
  await screen.findByRole("link", { name: /task-1-fork/ });
  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork"]);
  await waitFor(/** Settle the original member and detail reads. */ () => expect(client.isFetching()).toBe(0));
  detail.mockResolvedValue({ ...granted, name: "Benchmark after member removal", taskCount: 1 });
  vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mockResolvedValue({ items: [kept], total: 1, limit: 500, offset: 0 });

  await act(/** Deliver the membership notice sent to the existing View recipient. */ async () => {
    emitChange([`comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`]);
  });

  expect(await screen.findByRole("heading", { name: "Benchmark after member removal" })).toBeVisible();
  await waitFor(/** The removed private member must leave the open table. */ () =>
    expect(rowNames(), "MEMBER_NOTICE_DROPS_REMOVED_TASK").toEqual(["task-2-fork"]));
  expect(screen.queryByText(/Your access changed to View/)).not.toBeInTheDocument();
});

it("adopts saved members when an order response arrives after downgrade", /** A late save must not replace the clean baseline set by the grant reset. */ async () => {
  const first = member(1);
  const second = member(2);
  serve([first, second]);
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 2, canEdit: true, canShare: false, canLaunch: true });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  const pendingSave = Promise.withResolvers<void>();
  const save = vi.spyOn(customBenchmarksApi, "setCustomBenchmarkOrder").mockReturnValue(pendingSave.promise);
  const user = userEvent.setup();
  const { client } = renderDetail("tasks");
  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Save order" }));
  expect(save).toHaveBeenCalledWith(BENCHMARK_ID, [second.task.id, first.task.id], [first.task.id, second.task.id]);
  await waitFor(/** Settle all reads before delivering the downgrade. */ () => expect(client.isFetching()).toBe(0));
  detail.mockResolvedValue({ ...editable, canEdit: false, canLaunch: false });

  await act(/** Deliver the removal of Edit while the successful save response is pending. */ async () => {
    emitChange([`comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`]);
  });
  expect(await screen.findByText(/Your access changed to View/)).toBeVisible();
  expect(rowNames()).toEqual(["task-1-fork", "task-2-fork"]);

  const members = vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers);
  const memberReads = members.mock.calls.length;
  const savedMembers = Promise.withResolvers<Awaited<ReturnType<typeof customBenchmarksApi.fetchCustomBenchmarkMembers>>>();
  members.mockReturnValue(savedMembers.promise);
  await act(/** Deliver the successful save response after the draft reset. */ async () => pendingSave.resolve());
  await waitFor(/** Wait until the completed save has asked for current members. */ () => expect(members).toHaveBeenCalledTimes(memberReads + 1));
  await act(/** Return the order committed while the viewer still had Edit. */ async () => {
    savedMembers.resolve({ items: [{ ...second, ordinal: 0 }, { ...first, ordinal: 1 }], total: 2, limit: 500, offset: 0 });
  });

  await waitFor(/** Show the server's committed order without reviving the discarded draft. */ () =>
    expect(rowNames(), "LATE_ORDER_SAVE_KEEPS_CLEAN_BASE").toEqual(["task-2-fork", "task-1-fork"]));
  expect(screen.queryByRole("button", { name: "Save order" })).not.toBeInTheDocument();
});

it.each(["Edit", "Archive…"])("clears the open %s state after refused access and regrant", /** Retry may restore access only to fresh detail, without the previously open form or confirmation. */ async (action) => {
  serve([member(1)]);
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 1, canEdit: true, canShare: false, canLaunch: true });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  const { client } = renderDetail("tasks");
  const user = userEvent.setup();
  const editForm = { name: "Edit benchmark" };
  const archive = { name: "Archive" };
  await chooseHeader(user, action);
  const draft = action === "Edit" ? screen.getByRole("region", editForm) : screen.getByRole("button", archive);
  expect(draft).toBeVisible();
  if (action === "Edit") fireEvent.change(within(draft).getByRole("textbox", { name: "name" }), { target: { value: "Private unsaved rename" } });
  await waitFor(/** Settle the initial benchmark reads before changing the server responses. */ () => expect(client.isFetching()).toBe(0));
  const queryKey = customBenchmarkKeys.detail(identityStore.PRESETS.contributor.userId, BENCHMARK_ID);
  detail.mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Temporarily unavailable", 503));
  await act(/** Simulate a transient refresh failure while the draft stays open. */ async () => {
    await client.refetchQueries({ queryKey, exact: true });
  });
  expect(await screen.findByText("Temporarily unavailable")).toBeVisible();
  expect(draft).toBeVisible();
  detail.mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Share removed", 404));
  await act(/** Reread after the viewer's committed share removal. */ async () => {
    await client.refetchQueries({ queryKey, exact: true });
  });
  expect(await screen.findByText("Share removed")).toBeVisible();
  expect(draft).not.toBeInTheDocument();

  const restoredName = "Benchmark after regrant";
  detail.mockResolvedValue({ ...editable, name: restoredName });
  await user.click(screen.getByRole("button", { name: "Retry" }));

  expect(await screen.findByRole("heading", { name: restoredName })).toBeVisible();
  const stale = action === "Edit" ? screen.queryByRole("region", editForm) : screen.queryByRole("button", archive);
  const refusalMarker = action === "Edit" ? "REFUSAL_CLEARS_PARENT_DRAFT" : "REFUSAL_CLEARS_ARCHIVE_CONFIRMATION";
  expect(stale, refusalMarker).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Benchmark actions" })).toBeEnabled();
});

it("keeps the member draft when archiving masks the Edit grant", /** An archived detail reports no effective Edit access without changing the share. */ async () => {
  serve([member(1), member(2)]);
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 2, canEdit: true, canShare: false, canLaunch: true });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  const user = userEvent.setup();
  const { client } = renderDetail("tasks");
  await chooseRowAction(user, "task-1-fork", "Remove from benchmark");
  await user.click(screen.getByRole("button", { name: "Remove task-1-fork" }));
  expect(rowNames()).toEqual(["task-2-fork"]);
  await waitFor(/** Settle the first detail and member reads. */ () => expect(client.isFetching()).toBe(0));
  detail.mockResolvedValue({ ...editable, archivedAt: "2026-11-27T18:00:00Z", canEdit: false, canLaunch: false });

  await act(/** Read the archived detail as a normal refresh would. */ async () => {
    await client.refetchQueries({ queryKey: customBenchmarkKeys.detail(identityStore.PRESETS.contributor.userId, BENCHMARK_ID), exact: true });
  });

  expect(await screen.findByText(/Archived\. Its tasks and runs stay readable/)).toBeVisible();
  expect.soft(rowNames(), "ARCHIVE_KEEPS_MEMBER_DRAFT").toEqual(["task-2-fork"]);
  expect.soft(screen.queryByText(/Your access changed to View/), "ARCHIVE_HAS_NO_SHARE_WARNING").not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Save order" })).not.toBeInTheDocument();
});

it("keeps open field and Standard drafts but disables their saves on archive", /** Fresh detail controls saving even when the open forms hold live settings snapshots. */ async () => {
  const first = member(1);
  const task = first.task;
  serve([first]);
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 1, canEdit: true, canShare: false, canLaunch: true });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: [] });
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroups").mockResolvedValue({
    version: "saved", archived: false, groups: [], run_groups: [],
    tasks: [{ task_id: task.id, task_name: task.name, org: task.org, versions: [task.version] }],
    task_versions: [task.version], harness_versions: { codex: ["1"] },
  });
  vi.spyOn(leaderboardApi, "fetchLeaderboardSettings").mockResolvedValue({
    version: "saved", task_ids: null, archived: false,
    tasks: [{ task_id: task.id, task_digest: task.digest, task_name: task.name }],
    source_group_id: null, source_unavailable: false, ignore_task_versions: false, run_groups: [],
  });
  vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue({
    items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
  });
  const { client } = renderDetail("leaderboard");
  await readyDefinitions();
  const user = userEvent.setup();
  await chooseHeader(user, "Edit");
  const field = within(screen.getByRole("region", { name: "Edit benchmark" }));
  const name = field.getByRole("textbox", { name: "name" });
  fireEvent.change(name, { target: { value: "Unsaved benchmark name" } });
  const fieldSave = field.getByRole("button", { name: "Save" });
  await waitFor(/** Wait for the required field choices to load. */ () => expect(fieldSave).toBeEnabled());

  await user.click(await screen.findByRole("button", { name: "Create group" }));
  const group = await screen.findByRole("textbox", { name: "Group name" });
  fireEvent.change(group, { target: { value: "Unsaved group name" } });
  const groupSave = screen.getByRole("button", { name: "Save group and recalculate" });
  expect(groupSave).toBeEnabled();

  await user.click(screen.getByRole("button", { name: "Leaderboard settings" }));
  const version = await screen.findByRole("combobox", { name: "Task version matching" });
  await user.selectOptions(version, "any");
  const legacySave = screen.getByRole("button", { name: "Save and recalculate" });
  expect(legacySave).toBeEnabled();
  await waitFor(/** Settle the live settings snapshots before archiving the detail. */ () => expect(client.isFetching()).toBe(0));
  detail.mockResolvedValue({ ...editable, archivedAt: "2026-11-27T18:00:00Z", canEdit: false, canLaunch: false });

  await act(/** Deliver the fresh archived detail without replacing any form's choices. */ async () => {
    await client.refetchQueries({ queryKey: customBenchmarkKeys.detail(identityStore.PRESETS.contributor.userId, BENCHMARK_ID), exact: true });
  });

  expect(await screen.findByText(/Archived\. Its tasks and runs stay readable/)).toBeVisible();
  expect(name).toBeVisible();
  expect(name).toHaveValue("Unsaved benchmark name");
  expect(group).toBeVisible();
  expect(group).toHaveValue("Unsaved group name");
  expect(version).toBeVisible();
  expect(version).toHaveValue("any");
  expect.soft(fieldSave, "ARCHIVE_FIELD_CANNOT_SAVE").toBeDisabled();
  expect.soft(groupSave, "ARCHIVE_STANDARD_GROUP_CANNOT_SAVE").toBeDisabled();
  expect.soft(legacySave, "ARCHIVE_STANDARD_SETTINGS_CANNOT_SAVE").toBeDisabled();
});

it("keeps Standard readable and disables editing after a live share downgrade", /** Close the open Standard settings while retaining the comparison. */ async () => {
  const first = member(1);
  serve([first]);
  const editable = customBenchmark({ ownerId: "another-account", canEdit: true, canShare: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  const summary = vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: [] });
  vi.spyOn(leaderboardApi, "fetchLeaderboardSettings").mockResolvedValue({
    version: "saved",
    task_ids: null,
    archived: false,
    tasks: [{ task_id: first.task.id, task_digest: first.task.digest, task_name: first.task.name }],
    source_group_id: null,
    source_unavailable: false,
    ignore_task_versions: false,
    run_groups: [],
  });
  vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue({
    items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
  });
  const { client } = renderDetail("leaderboard");
  await readyDefinitions();
  expect(await screen.findByText(/No configuration has completed/)).toBeVisible();
  const create = await screen.findByRole<HTMLButtonElement>("button", { name: "Create group" });
  expect(create).toBeEnabled();
  await userEvent.click(screen.getByRole("button", { name: "Leaderboard settings" }));
  const save = { name: "Save and recalculate" };
  expect(await screen.findByRole("button", save)).toBeEnabled();
  const subject = `comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`;
  await waitFor(/** Settle the reads and wait for the recipient subscription. */ () => {
    expect(client.isFetching()).toBe(0);
    expect(streamSubjects()).toContain(subject);
  });
  const detailReads = detail.mock.calls.length;
  const summaryReads = summary.mock.calls.length;
  detail.mockResolvedValue({ ...editable, canEdit: false });

  await act(/** Deliver the current recipient's downgrade. */ async () => { emitChange([subject]); });

  await waitFor(/** Wait for the downgraded detail to disable group creation. */ () => expect(create.disabled, "STANDARD_DOWNGRADE_CONTROLS").toBe(true));
  expect(detail).toHaveBeenCalledTimes(detailReads + 1);
  expect(summary).toHaveBeenCalledTimes(summaryReads + 1);
  expect(screen.getByRole("button", { name: "Leaderboard settings" })).toBeDisabled();
  expect(screen.queryByRole("button", save), "DOWNGRADE_CLOSED_STANDARD_FORM").not.toBeInTheDocument();
  expect(screen.getByText(/No configuration has completed/)).toBeVisible();
});

it("ignores a pending Standard editor load after a live share downgrade", /** A choices response from the retired edit session must not open a form. */ async () => {
  const task = member(1).task;
  serve([member(1)]);
  const editable = customBenchmark({ ownerId: "another-account", canEdit: true, canShare: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockResolvedValue({ archived: false, groups: [] });
  vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue({
    items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
  });
  const choices = Promise.withResolvers<leaderboardApi.LeaderboardGroups>();
  const groups = vi.spyOn(leaderboardApi, "fetchLeaderboardGroups").mockReturnValue(choices.promise);
  const { client } = renderDetail("leaderboard");
  await readyDefinitions();
  const create = await screen.findByRole("button", { name: "Create group" });
  await waitFor(/** Let the initial Standard and detail reads finish. */ () => expect(client.isFetching()).toBe(0));
  await userEvent.click(create);
  expect(await screen.findByText("Loading editor choices…")).toBeVisible();
  expect(groups).toHaveBeenCalledOnce();
  const recipient = identityStore.PRESETS.contributor.userId;
  detail.mockResolvedValue({ ...editable, canEdit: false, canLaunch: false });

  await act(/** Downgrade the grant while the choices request stays pending. */ async () => {
    emitChange([`comparison_definition:${BENCHMARK_ID}:${recipient}`]);
  });
  expect(await screen.findByText(/Your access changed to View/)).toBeVisible();
  expect(create).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Save group and recalculate" })).not.toBeInTheDocument();

  await act(/** Complete the already-started choices request after the downgrade. */ async () => {
    choices.resolve({
      version: "saved", archived: false, groups: [], run_groups: [],
      tasks: [{ task_id: task.id, task_name: task.name, org: task.org, versions: [task.version] }],
      task_versions: [task.version], harness_versions: {},
    });
    await choices.promise;
  });
  await waitFor(/** Settle the old choices completion before checking the editor. */ () => expect(client.isFetching()).toBe(0));
  expect(screen.queryByRole("button", { name: "Save group and recalculate" }), "DOWNGRADE_IGNORES_OLD_GROUP_CHOICES").not.toBeInTheDocument();
  expect(screen.getByText(/No configuration has completed/)).toBeVisible();
});

it("closes an open Model group draft on a live share downgrade", /** Losing Edit closes the draft and keeps the saved rankings readable. */ async () => {
  serve([member(1)]);
  const editable = customBenchmark({ ownerId: "another-account", canEdit: true, canShare: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  vi.spyOn(modelGroupsApi, "fetchModelGroupSummary").mockResolvedValue(modelGroupsApi.modelGroupSummarySchema.parse(modelSettings()));
  vi.spyOn(modelGroupsApi, "fetchModelGroupSettings").mockResolvedValue(modelGroupsApi.modelGroupSettingsSchema.parse(modelSettings()));
  vi.spyOn(modelGroupsApi, "fetchModelGroupPage").mockResolvedValue(modelGroupsApi.modelGroupPageSchema.parse(modelPage()));
  vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: "custom", settings_ids: { custom: MODEL_SETUP } });
  const { client } = renderDetail("leaderboard");
  await readyDefinitions();
  const ranks = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(ranks).getByText(savedModel.name)).toBeVisible();
  const manage = screen.getByRole("button", { name: /Manage model groups/ });
  if (manage.getAttribute("aria-expanded") === "false") await userEvent.click(manage);
  await userEvent.click(await screen.findByRole("button", { name: "Create model group" }));
  const form = { name: "Model group editor" };
  expect(await screen.findByRole("region", form)).toBeVisible();
  await waitFor(/** Settle the first Model and detail reads. */ () => expect(client.isFetching()).toBe(0));
  const savedName = "Model detail after downgrade";
  detail.mockResolvedValue({ ...editable, canEdit: false, name: savedName });

  await act(/** Deliver the downgrade to the open Model editor. */ async () => { emitChange([`comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`]); });

  expect(await screen.findByRole("heading", { name: savedName })).toBeVisible();
  expect(screen.queryByRole("region", form), "DOWNGRADE_CLOSED_MODEL_FORM").not.toBeInTheDocument();
  expect(within(ranks).getByText(savedModel.name)).toBeVisible();
});

it.each([
  { permission: "View", canEdit: false },
  { permission: "Edit", canEdit: true },
])("hides a private member after live removal of $permission access on Tasks", /** A committed recipient notice takes away the data and controls on the open page. */ async ({ canEdit }) => {
  serve([member(1)]);
  const recipient = identityStore.PRESETS.contributor.userId;
  const task = { name: /task-1-fork/ };
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(
    customBenchmark({ ownerId: "another-account", taskCount: 1, canEdit, canLaunch: canEdit, canShare: false }),
  );
  const { client } = renderDetail("tasks");
  expect(await screen.findByRole("link", task)).toBeVisible();
  if (canEdit) {
    await userEvent.click(screen.getByRole("checkbox", { name: "Select Task 1" }));
    expect(await screen.findByRole("button", { name: "Start mocked launch" })).toBeEnabled();
  }
  await waitFor(/** Finish the initial detail and task reads. */ () => expect(client.isFetching()).toBe(0));
  detail.mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Benchmark not found", 404));

  await act(/** Deliver only the removed recipient's notice. */ async () => { emitChange([`comparison_definition:${BENCHMARK_ID}:${recipient}`]); });

  await waitFor(/** Wait for the inaccessible member to disappear. */ () => expect(screen.queryByRole("link", task), "REVOKED_PRIVATE_MEMBER").not.toBeInTheDocument());
  expect(screen.getByRole("alert")).toHaveTextContent("Benchmark not found");
  expect(screen.queryByRole("button", { name: "Start mocked launch" })).not.toBeInTheDocument();
});

it("hides refused benchmark detail while members are still refreshing", /** A member read must not delay the recipient's permission check. */ async () => {
  const savedMember = member(1);
  serve([savedMember]);
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(
    customBenchmark({ ownerId: "another-account", taskCount: 1, canEdit: false, canLaunch: false, canShare: false }),
  );
  const { client } = renderDetail("tasks");
  const table = { name: "Benchmark tasks" };
  const tasksTab = { name: /^Tasks\b/ };
  expect(await screen.findByRole("table", table)).toBeVisible();
  expect(screen.getByRole("tab", tasksTab)).toBeVisible();
  await waitFor(/** Settle the initial detail and member reads. */ () => expect(client.isFetching()).toBe(0));

  const recipient = identityStore.PRESETS.contributor.userId;
  const memberQuery = { queryKey: customBenchmarkKeys.members(recipient, BENCHMARK_ID), exact: true };
  const memberPage = { items: [savedMember], total: 1, limit: 500, offset: 0 };
  const heldMembers = Promise.withResolvers<typeof memberPage>();
  vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mockReturnValue(heldMembers.promise);
  try {
    await act(/** Keep the member refresh in flight through the notice. */ async () => { void client.refetchQueries(memberQuery); });
    expect(client.isFetching(memberQuery)).toBe(1);
    detail.mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Benchmark not found", 404));
    await act(/** Deliver the recipient's own share removal notice. */ async () => {
      emitChange([`comparison_definition:${BENCHMARK_ID}:${recipient}`]);
    });

    await waitFor(/** The refused detail hides both controls while members are held. */ () => expect({
      table: screen.queryByRole("table", table) !== null,
      tasksTab: screen.queryByRole("tab", tasksTab) !== null,
    }, "REFUSAL_HIDES_CONTENT_WHILE_MEMBERS_PENDING").toEqual({ table: false, tasksTab: false }));
    expect(screen.getByRole("alert")).toHaveTextContent("Benchmark not found");
    expect(client.isFetching(memberQuery)).toBe(1);
  } finally {
    await act(/** Release the held response after the immediate refusal check. */ async () => heldMembers.resolve(memberPage));
  }
});

it("withdraws prompt editing while keeping the published prompt readable", /** Only the matching recipient and benchmark notice makes the editor read-only. */ async () => {
  serve([member(1)]);
  const prompts = createPromptWorkspaceTestFixture();
  prompts.reset();
  prompts.state.listing = twoTasks(false);
  prompts.remember([SKILL], BENCHMARK_ID);
  const recipient = identityStore.PRESETS.contributor.userId;
  const published = customBenchmark({
    ownerId: "another-account", visibility: "public", locked: true, taskCount: 1, hasPrompts: true,
    canEdit: true, canShare: false, canLaunch: true,
  });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(published);
  const { client } = renderDetail("prompts");
  const editor = { name: `Edit ${SKILL}` };
  expect(await screen.findByRole("textbox", editor)).not.toHaveAttribute("readonly");
  await waitFor(/** Wait for the initial saved prompt text. */ () => expect(screen.getByRole("textbox", editor)).toHaveValue(prompts.state.fileText));
  const draft = "Unsaved prompt changes";
  fireEvent.change(screen.getByRole("textbox", editor), { target: { value: draft } });
  expect(screen.getByRole("textbox", editor)).toHaveValue(draft);
  await waitFor(/** Let the initial detail and prompt reads settle. */ () => expect(client.isFetching()).toBe(0));
  const detailReads = detail.mock.calls.length;
  detail.mockResolvedValue({ ...published, canEdit: false });

  await act(/** Deliver notices for an unrelated account and benchmark. */ async () => {
    emitChange([
      `comparison_definition:${BENCHMARK_ID}:different-recipient`,
      `comparison_definition:3e75f836-bb6c-4052-9e14-5f48f87d090a:${recipient}`,
    ]);
  });
  await waitFor(/** Let any read started by an unrelated notice settle. */ () => expect(client.isFetching()).toBe(0));
  expect(detail, "UNRELATED_NOTICE_SKIPS_DETAIL_READ").toHaveBeenCalledTimes(detailReads);
  expect(screen.getByRole("textbox", editor)).not.toHaveAttribute("readonly");
  expect(screen.getByRole("textbox", editor)).toHaveValue(draft);

  const savedInOtherTab = "# Updated in another tab\n";
  prompts.state.fileText = savedInOtherTab;
  await act(/** Deliver the actual recipient and benchmark notice. */ async () => { emitChange([`comparison_definition:${BENCHMARK_ID}:${recipient}`]); });

  await waitFor(/** Wait for the prompt to become read-only. */ () => expect(screen.getByRole("textbox", editor), "REVOKED_PUBLIC_PROMPT_EDIT").toHaveAttribute("readonly"));
  await waitFor(/** Read the saved version from the other tab through the still-open editor. */ () =>
    expect(screen.getByRole("textbox", editor), "DOWNGRADE_REFRESHES_SAVED_PROMPT").toHaveValue(savedInOtherTab));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it.each(["settled", "pending", "failed"] as const)("shows committed prompts after Edit-to-View withdraws recovery (%s listing)", /** A retained draft cannot keep the View recipient behind the old recovery screen. */ async (listingState) => {
  serve([member(1)]);
  const prompts = createPromptWorkspaceTestFixture();
  prompts.reset();
  const committed = { ...twoTasks(false), benchmark_id: BENCHMARK_ID };
  const folder = committed.tasks[0].folder;
  const retainedPath = `${folder}/steps/previous/instruction.md`;
  const retainedText = "Retained instruction from the previous import";
  prompts.state.listing = { ...committed, rebase_conflict: {
    message: "Retained instruction edits block this reimport", import_id: null,
    instructions: [{ path: retainedPath, folder, task_id: TASK, draft_id: DRAFT, revision_id: REVISION,
      size: retainedText.length, edited: true, changed_upstream: true, digest: `sha256:${"c".repeat(64)}` }],
  } };
  prompts.remember([SKILL], BENCHMARK_ID);
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 1, hasPrompts: true, canEdit: true, canShare: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  let hasEdit = true;
  let holdEditListing = false;
  let editListingStarted = false;
  let rejectViewListing = listingState === "failed";
  let viewListings = 0;
  const pendingListing = Promise.withResolvers<void>();
  const fetchPrompt = vi.mocked(fetch).getMockImplementation()!;
  vi.stubGlobal("fetch", vi.fn(/** Serve listings by grant and check the retained file identity. */ async (input: RequestInfo | URL, init?: RequestInit) => {
    const isListing = String(input).endsWith("/prompts") && (init?.method ?? "GET") === "GET";
    if (isListing && holdEditListing) {
      holdEditListing = false;
      const editListing = await fetchPrompt(input, init);
      editListingStarted = true;
      await pendingListing.promise;
      return editListing;
    }
    if (isListing && !hasEdit) {
      viewListings += 1;
      if (rejectViewListing) return Response.json({ detail: "Prompt listing unavailable" }, { status: 503 });
    }
    if (!String(input).endsWith(`/prompts/files/${retainedPath}`)) return fetchPrompt(input, init);
    const headers = new Headers(init?.headers);
    return hasEdit && headers.get("X-Prompt-Draft-Id") === DRAFT && headers.get("X-Prompt-Revision-Id") === REVISION
      ? new Response(retainedText)
      : Response.json({ detail: "Retained instruction changed; reload before continuing" }, { status: 409 });
  }));
  const { client } = renderDetail("prompts");
  const recovery = { name: "Prompt rebase recovery" };
  await userEvent.click(await screen.findByRole("button", { name: `Open ${retainedPath}` }));
  const editor = await screen.findByRole("textbox", { name: `Edit ${retainedPath}` });
  await waitFor(/** Open the exact retained text before asking the user to edit it. */ () => expect(editor).toHaveValue(retainedText));
  fireEvent.change(editor, { target: { value: "Unsaved retained changes" } });
  expect(within(screen.getByRole("region", recovery)).getByText("unsaved")).toBeVisible();
  expect(screen.queryByRole("checkbox", { name: SKILL })).not.toBeInTheDocument();
  await waitFor(/** Settle the opening reads before starting the held refresh. */ () => expect(client.isFetching()).toBe(0));
  const recipient = identityStore.PRESETS.contributor.userId;
  const listingQuery = { queryKey: promptWorkspaceKeys.listing(recipient, BENCHMARK_ID), exact: true };
  if (listingState === "failed") client.setQueryDefaults(listingQuery.queryKey, { retry: 1, retryDelay: 0 });
  if (listingState === "pending") {
    onTestFinished(/** Release the deferred read even if an earlier assertion fails. */ () => pendingListing.resolve());
    holdEditListing = true;
    await act(/** Start a normal listing refresh while the grant is still Edit. */ async () => { void client.refetchQueries(listingQuery); });
    await waitFor(/** Confirm that the pre-downgrade response was captured. */ () => expect(editListingStarted).toBe(true));
  }

  hasEdit = false;
  prompts.state.listing = committed;
  detail.mockResolvedValue({ ...editable, canEdit: false });
  await act(/** Notify the actual recipient while Prompts stays mounted. */ async () => {
    emitChange([`comparison_definition:${BENCHMARK_ID}:${recipient}`]);
  });

  expect(await screen.findByText(/Your access changed to View/)).toBeVisible();
  if (listingState === "pending") {
    expect(client.isFetching(listingQuery)).toBe(1);
    expect.soft(screen.queryByLabelText(recovery.name), "PENDING_DOWNGRADE_CLOSES_RECOVERY_REGION").not.toBeInTheDocument();
    expect.soft(screen.queryByLabelText(`Edit ${retainedPath}`), "PENDING_DOWNGRADE_CLOSES_RETAINED_TEXTBOX").not.toBeInTheDocument();
    await act(/** Deliver the captured Edit listing after the downgrade has rendered. */ async () => pendingListing.resolve());
  }
  if (listingState === "failed") {
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Prompt listing unavailable");
    expect(screen.queryByRole("region", recovery)).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: `Edit ${retainedPath}` })).not.toBeInTheDocument();
    expect(screen.queryByRole("checkbox", { name: SKILL })).not.toBeInTheDocument();
    const retry = within(alert).queryByRole("button", { name: "Retry" });
    expect(retry, "DOWNGRADE_LISTING_FAILURE_HAS_RETRY").toBeVisible();
    const wasOnline = onlineManager.isOnline();
    onTestFinished(/** Restore the browser state after the test. */ () => {
      focusManager.setFocused(undefined);
      onlineManager.setOnline(wasOnline);
    });
    rejectViewListing = false;
    await act(/** Focus leaves the failed listing waiting for Retry. */ async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    expect(viewListings).toBe(1);
    await act(/** Reconnect leaves the failed listing waiting for Retry. */ async () => {
      onlineManager.setOnline(false);
      onlineManager.setOnline(true);
    });
    expect(viewListings, "RECONNECT_WAITS_FOR_PROMPT_RETRY").toBe(1);
    await userEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(viewListings).toBe(2);
  }
  await waitFor(/** The committed tree must replace the retained listing. */ () => {
    const checkbox = screen.queryByRole("checkbox", { name: SKILL });
    expect(checkbox !== null, "DOWNGRADE_SHOWS_COMMITTED_PROMPT_TREE").toBe(true);
    expect(checkbox).toBeVisible();
  });
  expect(screen.queryByRole("region", recovery)).not.toBeInTheDocument();
  const committedEditor = await screen.findByRole("textbox", { name: `Edit ${SKILL}` });
  expect(committedEditor).toHaveAttribute("readonly");
  await waitFor(/** The normal editor exposes the committed text, without the retained revision. */ () => expect(committedEditor).toHaveValue(prompts.state.fileText));
});

it("keeps the first Prompts listing retry after Edit-to-View", /** A downgrade before opening Prompts has no cached conflict. */ async () => {
  serve([member(1)]);
  const prompts = createPromptWorkspaceTestFixture();
  prompts.reset();
  prompts.state.listing = { ...twoTasks(false), benchmark_id: BENCHMARK_ID };
  let listingReads = 0;
  const fetchPrompt = vi.mocked(fetch).getMockImplementation()!;
  vi.stubGlobal("fetch", vi.fn(/** Fail the first listing read, then serve the committed listing. */ async (input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).endsWith("/prompts") && (init?.method ?? "GET") === "GET") {
      listingReads += 1;
      if (listingReads === 1) return Response.json({ detail: "Prompt listing unavailable" }, { status: 503 });
    }
    return fetchPrompt(input, init);
  }));
  const editable = customBenchmark({ ownerId: "another-account", taskCount: 1, hasPrompts: true, canEdit: true, canShare: false });
  const detail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(editable);
  const { client } = renderDetail("tasks");
  await screen.findByRole("tab", { name: "Prompts" });
  const recipient = identityStore.PRESETS.contributor.userId;
  client.setQueryDefaults(promptWorkspaceKeys.listing(recipient, BENCHMARK_ID), { retry: 1, retryDelay: 0 });

  detail.mockResolvedValue({ ...editable, canEdit: false });
  await act(/** Downgrade the grant before the first Prompts visit. */ async () => emitChange([`comparison_definition:${BENCHMARK_ID}:${recipient}`]));
  expect(await screen.findByText(/Your access changed to View/)).toBeVisible();
  expect(listingReads).toBe(0);
  await userEvent.click(screen.getByRole("tab", { name: "Prompts" }));

  expect(await screen.findByRole("checkbox", { name: SKILL })).toBeVisible();
  expect(listingReads).toBe(2);
});

it("refreshes the Standard page on focus for a published non-owner", /** Public viewers outside the explicit grant audience keep a focus read. */ async () => {
  serve([member(1)]);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(
    customBenchmark({ ownerId: "another-account", visibility: "public", canEdit: false, canShare: false }),
  );
  const answer = {
    items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
  };
  const leaderboard = vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue(answer);
  onTestFinished(/** Reset the focus state shared by the file's query clients. */ () => { focusManager.setFocused(undefined); });
  const { client } = renderDetail("leaderboard");
  await readyDefinitions();
  expect(await screen.findByText(/No configuration has completed/)).toBeVisible();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const before = leaderboard.mock.calls.length;
  const now = Date.now.bind(Date);
  vi.spyOn(Date, "now").mockImplementation(() => now() + 60_000);
  leaderboard.mockResolvedValue({ ...answer, building: true });

  await act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

  await waitFor(() => expect(leaderboard.mock.calls.length, "PUBLIC_FOCUS_PAGE_WAKE").toBe(before + 1));
  expect(await screen.findByText(leaderboardApi.BUILDING_PAGE)).toBeVisible();
});

it("refreshes the Model summary and page on focus for a published non-owner", /** Verify the actual detail's fallback for a viewer outside the recipient audience. */ async () => {
  serve([member(1)]);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(
    customBenchmark({ ownerId: "another-account", visibility: "public", canEdit: false, canShare: false }),
  );
  const initialSummary = modelGroupsApi.modelGroupSummarySchema.parse(modelSettings({ editable: false }));
  const initialPage = modelGroupsApi.modelGroupPageSchema.parse(modelPage());
  const summary = vi.spyOn(modelGroupsApi, "fetchModelGroupSummary").mockResolvedValue(initialSummary);
  const scores = vi.spyOn(modelGroupsApi, "fetchModelGroupPage").mockResolvedValue(initialPage);
  vi.spyOn(modelGroupsApi, "fetchModelGroupDefault").mockResolvedValue({ audience: "custom", settings_ids: { custom: MODEL_SETUP } });

  onTestFinished(/** Clear the shared focus state after the test. */ () => focusManager.setFocused(undefined));
  installFakeEventSource();
  const client = new QueryClient({
    defaultOptions: { queries: { refetchOnWindowFocus: false, retry: false, gcTime: 0 } },
  });
  window.history.replaceState(null, "", "/?view=leaderboard");
  render(<LiveQueryProvider client={client}>
    <CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="leaderboard" />
  </LiveQueryProvider>);
  await readyDefinitions();
  const table = await screen.findByRole("table", { name: "Ranked configurations" });
  expect(within(table).getByText(savedModel.name)).toBeVisible();
  await waitFor(() => expect(client.isFetching()).toBe(0));
  const before = { summary: summary.mock.calls.length, page: scores.mock.calls.length };
  const name = "Current Model comparison";
  summary.mockResolvedValue({ ...initialSummary, version: "v2", groups: [{ ...savedModel, name }] });
  const pageRead = Promise.withResolvers<typeof initialPage>();
  scores.mockReturnValue(pageRead.promise);
  const updatedPage = modelGroupsApi.modelGroupPageSchema.parse(modelPage({ items: [modelRow({ model_group_name: name })] }));

  try {
    await act(async () => { focusManager.setFocused(false); focusManager.setFocused(true); });
    // The focus reads must happen before the score result can trigger its own metadata refresh.
    await waitFor(() => expect(summary.mock.calls.length, "PUBLIC_MODEL_FOCUS_SUMMARY").toBe(before.summary + 1));
    await waitFor(() => expect(scores.mock.calls.length, "PUBLIC_MODEL_FOCUS_PAGE").toBe(before.page + 1));
  } finally {
    await act(async () => { pageRead.resolve(updatedPage); });
  }
  expect(await within(table).findByText(name)).toBeVisible();
});

it("refreshes an open leaderboard when its watched run settles", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  try {
    serve([member(1)]);
    const groups = vi.spyOn(runGroupsApi, "fetchRunGroups").mockResolvedValue(groupPage([runGroupWith(1)]));
    const leaderboard = vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockResolvedValue({
      items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false,
    });
    renderDetail("leaderboard");
    await readyDefinitions();
    await screen.findByText(/No configuration has completed/);
    await waitFor(() => expect(groups).toHaveBeenCalled());
    const before = leaderboard.mock.calls.length;
    groups.mockResolvedValue(groupPage([runGroupWith(0)]));
    await act(() => vi.advanceTimersByTimeAsync(120_000));
    expect(leaderboard).toHaveBeenCalledTimes(before);
    await act(async () => { emitChange([`run_group:${GROUP}`]); });
    await waitFor(() => expect(leaderboard).toHaveBeenCalledTimes(before + 1));
  } finally {
    vi.useRealTimers();
  }
});

it("lets a running leaderboard read finish when the first group read is already settled", async () => {
  serve([member(1)]);
  let finishGroups!: (value: ReturnType<typeof groupPage>) => void;
  vi.spyOn(runGroupsApi, "fetchRunGroups").mockImplementationOnce(() => new Promise((resolve) => { finishGroups = resolve; }));
  let finishLeaderboard!: (value: Awaited<ReturnType<typeof leaderboardApi.fetchBenchmarkLeaderboard>>) => void;
  const leaderboard = vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard")
    .mockImplementationOnce(() => new Promise((resolve) => { finishLeaderboard = resolve; }));
  renderDetail("leaderboard");
  await readyDefinitions();
  await waitFor(() => expect(leaderboard).toHaveBeenCalledTimes(1));
  await act(async () => { finishGroups(groupPage([runGroupWith(0)])); });
  await act(async () => { finishLeaderboard({ items: [], total: 0, limit: 50, offset: 0, revision: "current", revisions: [], incomplete: [], unresolved_group_ids: [], building: false, partitions: [], exclusions: {}, ignore_task_versions: false, source_unavailable: false }); });
  expect(await screen.findByText(/No configuration has completed/)).toBeVisible();
  expect(leaderboard).toHaveBeenCalledTimes(1);
});

it("shows shared tasks without benchmark mutation controls for a viewer", async () => {
  serve([member(1), member(2)]);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(customBenchmark({ ownerId: "another-account", canEdit: false, canShare: false }));
  renderDetail();
  await screen.findByRole("table", { name: "Benchmark tasks" });
  expect(screen.queryByRole("button", { name: "Benchmark actions" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Move task-1-fork down" })).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Launch benchmark" })).not.toBeInTheDocument();
});


it("keeps sharing but hides deletion for an owner without write capability", async () => {
  serve([member(1)]);
  identityStore.setIdentity(identityStore.PRESETS.lab);
  vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(customBenchmark({ ownerId: identityStore.PRESETS.lab.userId, canShare: true, canEdit: true }));
  renderDetail();
  await userEvent.setup().click(await screen.findByRole("button", { name: "Benchmark actions" }));
  expect(screen.getByRole("menuitem", { name: "Share…" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: "Delete…" })).not.toBeInTheDocument();
});

/** The stored page draws at once from Zero while every REST read is still pending. */
it("renders the ready synced leaderboard while the groups summary and page GETs stall", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const replica = pageReplica((args) => ({ ...pageRow(args, { total: 81 }), benchmarkId: BENCHMARK_ID }));
  synced.zero = replica;
  serve([member(1)]);
  vi.spyOn(leaderboardApi, "fetchLeaderboardGroupsSummary").mockImplementation(() => new Promise(() => {}));
  vi.spyOn(leaderboardApi, "fetchBenchmarkLeaderboard").mockImplementation(() => new Promise(() => {}));
  renderDetail("leaderboard");
  expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
  expect(screen.getByText(/Calculated /)).toBeInTheDocument();
  expect(screen.getByText("Loading comparison groups…")).toBeInTheDocument();
  expect(leaderboardApi.fetchBenchmarkLeaderboard).not.toHaveBeenCalled();
  act(() => replica.publish(() => undefined));
  expect(screen.queryByRole("table", { name: "Ranked configurations" })).not.toBeInTheDocument();
  vi.unstubAllEnvs();
});

/** A REST request issued before removal cannot reauthorize the new fallback observer. */
it("ignores a late pre-revocation detail response and waits for fresh REST authority", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  let oldResponse!: (value: customBenchmarksApi.CustomBenchmark) => void;
  let freshResponse!: (value: customBenchmarksApi.CustomBenchmark) => void;
  const detail = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark")
    .mockImplementationOnce(() => new Promise((resolve) => { oldResponse = resolve; }))
    .mockImplementation(() => new Promise((resolve) => { freshResponse = resolve; }));
  renderDetail("leaderboard");
  await waitFor(() => expect(detail).toHaveBeenCalledTimes(1));
  expect(replica.requests).toHaveLength(1);
  act(() => replica.publish(() => undefined));
  await waitFor(() => expect(detail).toHaveBeenCalledTimes(2));
  await act(async () => { oldResponse(customBenchmark({ name: "Stale private response", canEdit: true, canShare: true })); });
  expect(screen.queryByRole("heading", { name: "Stale private response" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Benchmark actions" })).not.toBeInTheDocument();
  await act(async () => { freshResponse(customBenchmark({ name: "Fresh authorized response", canEdit: true, canShare: true })); });
  expect(await screen.findByRole("heading", { name: "Fresh authorized response" })).toBeInTheDocument();
  vi.unstubAllEnvs();
});

it("shares one stored-page subscription between the header and the leaderboard", async () => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  serve([member(1)]);
  const replica = pageReplica((args) => pageRow(args, { total: 81 }));
  synced.zero = replica;
  const view = renderDetail("leaderboard");
  try {
    expect(await screen.findByRole("table", { name: "Ranked configurations" })).toBeInTheDocument();
    expect(replica.requests).toHaveLength(1);
  } finally { view.unmount(); vi.unstubAllEnvs(); }
});

it("opens every member on its task page and offers Fork only where the viewer may run it", async () => {
  serve([{ ...member(1), canRun: true }, { ...member(2), canRun: false }]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmarks").mockResolvedValue([]);
  const user = userEvent.setup();

  renderDetail();
  const table = await screen.findByRole("table", { name: "Benchmark tasks" });
  const opens = await within(table).findAllByRole("link", { name: "Open" });
  expect(opens.map((link) => link.getAttribute("href"))).toEqual([
    `/tasks/${member(1).task.id}`,
    `/tasks/${member(2).task.id}`,
  ]);
  expect(within(table).getByRole("link", { name: /task-1-fork/ })).toHaveAttribute(
    "href",
    `/tasks/${member(1).task.id}`,
  );
  expect(screen.queryByRole("button", { name: "Fork dev-contributor/task-2-fork" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Fork dev-contributor/task-1-fork" }));
  expect(await screen.findByRole("dialog", { name: "Fork tasks" })).toBeVisible();
});

it("gives a View grantee Open on every member and no Fork or editing controls", async () => {
  serve([{ ...member(1), canRun: false }]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({ ownerId: "someone-else", canEdit: false, taskCount: 1 }),
  );

  renderDetail();
  const table = await screen.findByRole("table", { name: "Benchmark tasks" });
  expect(await within(table).findByRole("link", { name: "Open" })).toHaveAttribute(
    "href",
    `/tasks/${member(1).task.id}`,
  );
  expect(screen.queryByRole("button", { name: /^Fork / })).toBeNull();
  expect(screen.queryByRole("button", { name: "Actions for task-1-fork" })).toBeNull();
});

it("still opens members of an archived benchmark", async () => {
  serve([{ ...member(1), canRun: true }], true);

  renderDetail();
  const table = await screen.findByRole("table", { name: "Benchmark tasks" });
  expect(await within(table).findByRole("link", { name: "Open" })).toHaveAttribute(
    "href",
    `/tasks/${member(1).task.id}`,
  );
});

it("anchors its tab strip for the docs, so a click on any tab follows to the Tabs guide section", /** The tab strip is the custom-benchmark-tabs anchor and takes focus only from a reveal. */ async () => {
  serve([member(1)]);

  renderDetail();
  const tablist = await screen.findByRole("tablist", { name: "Benchmark views" });

  expect(tablist).toHaveAttribute("data-docs-target", "custom-benchmark-tabs");
  expect(tablist).toHaveAttribute("tabindex", "-1");
  expect(within(tablist).getByRole("tab", { name: "Analyze" })).toHaveAttribute("data-docs-view", "analyze");
});

it("opens its Analyze tab when the docs reader reveals an Analyze section", /** A reveal from another tab selects the Analyze tab. */ async () => {
  serve([member(1)]);
  window.history.replaceState(null, "", `/benchmarks/custom/${BENCHMARK_ID}`);

  renderDetail();
  const analyze = await screen.findByRole("tab", { name: "Analyze" });
  expect(analyze).toHaveAttribute("aria-selected", "false");
  await revealInApp("analyze-sectors");

  expect(analyze).toHaveAttribute("aria-selected", "true");
});

/** Waits until the members read has landed in *client*, so a row can name a view that has them. */
async function membersCached(client: QueryClient): Promise<void> {
  await waitFor(() => expect(client.getQueryData(customBenchmarkKeys.members(identityStore.PRESETS.contributor.userId, BENCHMARK_ID))).toBeDefined());
}

/** How each Tasks row of the mark table is arranged: the view shows what the row names. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "members read, benchmark detail pending": async () => {
    serve([member(1)]);
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockReturnValue(new Promise(() => undefined));
    const { client } = renderDetail();
    await membersCached(client);
    expect(screen.getByText("loading…")).toBeInTheDocument();
  },
  "members read, benchmark detail refused": async () => {
    serve([member(1)]);
    vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Benchmark not found", 404));
    const { client } = renderDetail();
    await screen.findByRole("alert");
    await membersCached(client);
  },
  "members and benchmark detail read": async () => {
    serve([member(1)]);
    renderDetail();
    await screen.findByRole("table", { name: "Benchmark tasks" });
  },
  "members cached with a retained failure": async () => {
    serve([member(1)]);
    const { client, ui } = reopenableDetail();
    await openWithRetainedFailure({
      ui,
      client,
      key: customBenchmarkKeys.members(identityStore.PRESETS.contributor.userId, BENCHMARK_ID),
      url: `/benchmarks/custom/${BENCHMARK_ID}?view=tasks`,
      loaded: async () => {
        await screen.findByRole("table", { name: "Benchmark tasks" });
        vi.mocked(customBenchmarksApi.fetchCustomBenchmarkMembers).mockRejectedValue(new Error("Members unavailable"));
      },
      failed: () => screen.findByRole("alert"),
    });
  },
  "benchmark detail cached with a retained ordinary failure": async () => {
    serve([member(1)]);
    const { client, ui } = reopenableDetail();
    await openWithRetainedFailure({
      ui,
      client,
      key: customBenchmarkKeys.detail(identityStore.PRESETS.contributor.userId, BENCHMARK_ID),
      url: `/benchmarks/custom/${BENCHMARK_ID}?view=tasks`,
      loaded: async () => {
        await screen.findByRole("table", { name: "Benchmark tasks" });
        vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Server error", 500));
      },
      failed: () => screen.findByRole("alert"),
    });
  },
  "benchmark detail cached with a retained access failure": async () => {
    serve([member(1)]);
    const { client, ui } = reopenableDetail();
    await openWithRetainedFailure({
      ui,
      client,
      key: customBenchmarkKeys.detail(identityStore.PRESETS.contributor.userId, BENCHMARK_ID),
      url: `/benchmarks/custom/${BENCHMARK_ID}?view=tasks`,
      loaded: async () => {
        await screen.findByRole("table", { name: "Benchmark tasks" });
        vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockRejectedValue(new customBenchmarksApi.CustomBenchmarkRequestError("Not allowed", 403));
      },
      failed: () => screen.findByRole("alert"),
    });
  },
};

it("has an arrangement for every custom-benchmark-detail row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("custom-benchmark-detail").map((row) => row.state).sort());
});

it.each(markCases("custom-benchmark-detail"))("sends $marks Tasks page_load with $state", async ({ state, marks }) => {
  visitFresh(`/benchmarks/custom/${BENCHMARK_ID}?view=tasks`);
  await MARK_STATES[state]();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("renders replicated header via Zero with 0 REST header/taxonomy reads", /** Confirm replicated Zero header renders without fetching detail or taxonomy REST endpoints. */ async () => {
  synced.benchmark = zeroCustomBenchmark({
    benchmarkId: BENCHMARK_ID,
    ownerId: identityStore.PRESETS.contributor.userId,
    name: "Zero Detail Header",
    description: "Loaded from Zero replica",
  });
  serve([member(1)]);
  const fetchDetail = vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark");
  const fetchTax = vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry");

  renderDetail();

  expect(await screen.findByRole("heading", { name: "Zero Detail Header" })).toBeInTheDocument();
  expect(screen.getByText("Software & Computing")).toBeInTheDocument();
  expect(screen.getByText("Coding & Software Maintenance")).toBeInTheDocument();
  expect(fetchDetail).not.toHaveBeenCalled();
  expect(fetchTax).not.toHaveBeenCalled();
});

it("immediately rechecks REST and closes a shared benchmark when comparison_definition fires over Zero", /** Verify comparison_definition SSE triggers REST recheck and hides header on 403. */ async () => {
  synced.benchmark = zeroCustomBenchmark({
    benchmarkId: BENCHMARK_ID,
    ownerId: "someone-else",
    name: "Shared Zero Detail",
    description: "Loaded from Zero replica",
  });
  serve([member(1)]);
  const fetchDetail = vi
    .mocked(customBenchmarksApi.fetchCustomBenchmark)
    .mockRejectedValue(Object.assign(new Error("Forbidden"), { status: 403 }));
  fetchDetail.mockClear();

  renderDetail("tasks");

  expect(await screen.findByRole("heading", { name: "Shared Zero Detail" })).toBeInTheDocument();
  expect(fetchDetail).not.toHaveBeenCalled();

  await act(async () => {
    emitChange([`comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`]);
  });

  await waitFor(() => expect(fetchDetail).toHaveBeenCalledTimes(1));
  await waitFor(() => expect(screen.queryByRole("heading", { name: "Shared Zero Detail" })).not.toBeInTheDocument());
});

it("refetches and renders updated fields immediately after saveFields while served from Zero", /** Verify saveFields runs post-Zero refetch and updates the rendered header before Zero replicates. */ async () => {
  synced.benchmark = zeroCustomBenchmark({
    benchmarkId: BENCHMARK_ID,
    ownerId: identityStore.PRESETS.contributor.userId,
    name: "Zero Old Name",
    description: "Loaded from Zero replica",
  });
  serve([member(1)]);
  const updated = customBenchmark({ name: "Saved Name Over Zero" });
  vi.spyOn(customBenchmarksApi, "updateCustomBenchmark").mockResolvedValue(updated);
  const fetchDetail = vi.mocked(customBenchmarksApi.fetchCustomBenchmark).mockResolvedValue(updated);
  fetchDetail.mockClear();
  const user = userEvent.setup();

  renderDetail();
  expect(await screen.findByRole("heading", { name: "Zero Old Name" })).toBeInTheDocument();
  expect(fetchDetail).not.toHaveBeenCalled();

  await chooseHeader(user, "Edit");
  const form = screen.getByRole("region", { name: "Edit benchmark" });
  const nameInput = within(form).getByRole("textbox", { name: "name" });
  await user.clear(nameInput);
  await user.type(nameInput, "Saved Name Over Zero");
  await user.click(within(form).getByRole("button", { name: "Save" }));

  await waitFor(() => expect(fetchDetail).toHaveBeenCalledTimes(1));
  expect(await screen.findByRole("heading", { name: "Saved Name Over Zero" })).toBeInTheDocument();
});

it("offers Update all from replicated Zero behindForks with 0 GET /behind-forks/summary calls", /** Confirm replicated Zero behind-forks flag renders Update all without REST summary fetches. */ async () => {
  synced.benchmark = {
    ...zeroCustomBenchmark({
      benchmarkId: BENCHMARK_ID,
      ownerId: identityStore.PRESETS.contributor.userId,
      name: "Zero Behind Forks",
    }),
    behindForks: { ownerId: identityStore.PRESETS.contributor.userId, hasUpdates: true },
  };
  serve([member(1)]);
  const fetchBehindSummary = vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary");
  fetchBehindSummary.mockClear();
  const user = userEvent.setup();

  renderDetail();

  expect(await screen.findByRole("heading", { name: "Zero Behind Forks" })).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  expect(await screen.findByRole("menuitem", { name: "Update all to latest version" })).toBeVisible();
  expect(fetchBehindSummary).not.toHaveBeenCalled();
});

it("does not refetch custom benchmark detail on initial SSE ready while served from Zero, yet still rechecks on change, resync and reconnect", /** Confirm Zero-answered detail skips initial ready catch-up while preserving change, resync and reconnect recovery. */ async () => {
  synced.benchmark = zeroCustomBenchmark({
    benchmarkId: BENCHMARK_ID,
    ownerId: "someone-else",
    name: "Shared Zero Detail",
    description: "Loaded from Zero replica",
  });
  serve([member(1)]);
  const fetchDetail = vi
    .mocked(customBenchmarksApi.fetchCustomBenchmark)
    .mockResolvedValue(customBenchmark({ ownerId: "someone-else", canEdit: false, name: "Shared Zero Detail" }));
  fetchDetail.mockClear();
  const subject = `comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`;
  installFakeEventSource();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });

  render(
    <LiveQueryProvider client={client}>
      <CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="tasks" />
    </LiveQueryProvider>,
  );

  expect(await screen.findByRole("heading", { name: "Shared Zero Detail" })).toBeInTheDocument();
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  await act(async () => { markReady(); });
  expect(fetchDetail).not.toHaveBeenCalled();

  await act(async () => { emitChange([subject]); });
  await waitFor(() => expect(fetchDetail).toHaveBeenCalledTimes(1));

  await act(async () => { FakeSource.instances.at(-1)!.emit("resync"); });
  await waitFor(() => expect(fetchDetail).toHaveBeenCalledTimes(2));

  await act(async () => {
    const stream = FakeSource.instances.at(-1)!;
    stream.onerror?.();
    stream.emit("ready");
  });
  await waitFor(() => expect(fetchDetail).toHaveBeenCalledTimes(3));
});

it("keeps SSE ready catch-up on members when partial Zero keeps REST rows, and skips it for whole Zero members", /** Confirm members catchUp tracks restFallbackPending while skipping ready for a whole Zero list. */ async () => {
  synced.benchmark = zeroCustomBenchmark({
    benchmarkId: BENCHMARK_ID,
    ownerId: "someone-else",
    name: "Shared Zero Detail",
    description: "Loaded from Zero replica",
  });
  serve([member(1)]);
  const subject = `comparison_definition:${BENCHMARK_ID}:${identityStore.PRESETS.contributor.userId}`;
  const membersKey = customBenchmarkKeys.members(identityStore.PRESETS.contributor.userId, BENCHMARK_ID);
  const partialMember = {
    benchmarkId: BENCHMARK_ID, ordinal: 0, taskId: member(1).task.id, taskDigest: member(1).task.digest,
    contributorId: "someone-else", org: "dev-contributor", name: "task-1-fork", title: "Task 1",
    domain: null, category: null, difficulty: null, tags: [], appSlugs: [], primaryDomainKey: null,
    primaryCapabilityKey: null, visibility: "private", provenance: "human", state: "accepted", version: 1,
    digest: member(1).task.digest, forkedFromDigest: null, signedInRunCount: 0, signedInGradedTrialCount: 0,
    runReadiness: { runnable: true, admission: "accepted", reason: null }, runKeys: [], viewerCounts: [],
    forkFacts: null, createdAt: Date.parse("2026-12-01T00:00:00Z"),
  };
  installFakeEventSource();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const ui = <LiveQueryProvider client={client}><CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="tasks" /></LiveQueryProvider>;
  const { rerender } = render(ui);
  await waitFor(() => expect(client.getQueryState(membersKey)?.status).toBe("success"));
  await waitFor(() => expect(streamSubjects()).toContain(subject));

  // Whole Zero members: initial SSE ready leaves the members query un-invalidated.
  synced.members = { items: [partialMember], partial: false };
  rerender(ui);
  await act(async () => { markReady(); });
  expect(client.getQueryState(membersKey)?.isInvalidated).toBe(false);

  // Partial Zero window keeping REST rows (`restFallbackPending: true`): a fresh subject-bearing ready invalidates it without first omitting the subject.
  const partialClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  partialClient.setQueryData(membersKey, [member(1)]);
  synced.members = { items: [partialMember], partial: true };
  installFakeEventSource();
  render(<LiveQueryProvider client={partialClient}><CustomBenchmarkDetail benchmarkId={BENCHMARK_ID} initialView="tasks" /></LiveQueryProvider>);
  await waitFor(() => expect(streamSubjects()).toContain(subject));
  await act(async () => { markReady(); });
  expect(partialClient.getQueryState(membersKey)?.isInvalidated).toBe(true);
});

it("opens the export drawer with the selected tasks", async (context) => {
  context.onTestFinished(installTestDialog());
  serve([member(1), member(2)]);
  renderDetail();
  fireEvent.click(await screen.findByRole("checkbox", { name: "Select Task 1" }));
  fireEvent.click(screen.getByRole("button", { name: "Export training data…" }));
  expect(screen.getByRole("combobox", { name: "Tasks" })).toHaveDisplayValue("Selected (1)");
  expect(screen.getByRole("option", { name: "Current page (2)" })).toBeInTheDocument();
});
