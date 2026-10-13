import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";

import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import { CustomBenchmarkRequestError, type TaskDeletionPreview } from "@/data/custom-benchmarks-client";

import { ownTask } from "../app/(app)/tasks/page.test-support";
import { queryKeys } from "@/data/hooks";

import { TaskDeleteMenu } from "./task-delete";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** A preview shaped like `POST /tasks/{id}/delete/preview` after the client maps it. */
function preview(token: string, runCount = 2): TaskDeletionPreview {
  return {
    name: "page-zero",
    version: 1,
    runCount,
    trialCount: runCount,
    benchmarkCount: 0,
    runGroupCount: 0,
    previewToken: token,
  };
}

/** Renders one row's menu under a query client the delete rereads through. */
function renderMenu() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const reread = vi.spyOn(client, "invalidateQueries");
  render(
    <QueryClientProvider client={client}>
      <TaskDeleteMenu task={ownTask()} />
    </QueryClientProvider>,
  );
  return { client, reread };
}

/** Opens the row's menu and picks Delete task…. */
async function openDelete(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Actions for acme/page-zero" }));
  await user.click(screen.getByRole("menuitem", { name: "Delete task…" }));
}

it("previews again after a refused delete, so Delete task can be retried", async () => {
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion")
    .mockResolvedValueOnce(preview("first"))
    .mockResolvedValueOnce(preview("second", 3));
  const remove = vi
    .spyOn(customBenchmarksApi, "deleteTask")
    .mockRejectedValueOnce(new CustomBenchmarkRequestError("Runs changed since the preview", 409));
  const user = userEvent.setup();

  renderMenu();
  await openDelete(user);
  await user.click(await screen.findByRole("button", { name: "Delete task" }));

  expect(await screen.findByText("Runs changed since the preview")).toBeInTheDocument();
  expect(await screen.findByText(/with 3 runs/)).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Delete task" }));
  expect(remove).toHaveBeenLastCalledWith(ownTask().id, "second");
});

it("drops the row when the re-preview after a failed delete finds the version gone", async () => {
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion")
    .mockResolvedValueOnce(preview("first"))
    .mockRejectedValueOnce(new CustomBenchmarkRequestError("Not found", 404));
  vi.spyOn(customBenchmarksApi, "deleteTask").mockRejectedValueOnce(new Error("Network error"));
  const user = userEvent.setup();

  const { reread } = renderMenu();
  await openDelete(user);
  await user.click(await screen.findByRole("button", { name: "Delete task" }));

  expect(await screen.findByRole("button", { name: "Actions for acme/page-zero" })).toBeInTheDocument();
  expect(reread).toHaveBeenCalledWith({ queryKey: ["tasks"] });
  // Review (delete menus): a group's own read changes too, as the other delete paths reread it.
  expect(reread).toHaveBeenCalledWith({ queryKey: ["run-group"] });
});

it("ignores a preview that lands after Keep", async () => {
  let land: (value: TaskDeletionPreview) => void = () => undefined;
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion")
    .mockReturnValueOnce(new Promise((resolve) => (land = resolve)))
    .mockResolvedValueOnce(preview("fresh", 5));
  const user = userEvent.setup();

  renderMenu();
  await openDelete(user);
  await user.click(screen.getByRole("button", { name: "Keep" }));
  await openDelete(user);
  expect(await screen.findByText(/with 5 runs/)).toBeInTheDocument();
  land(preview("stale", 9));

  await new Promise((resolve) => setTimeout(resolve, 0));
  expect(screen.queryByText(/with 9 runs/)).toBeNull();
});

it("forgets the deleted version's own reads, so going back to it never shows it cached", async () => {
  vi.spyOn(customBenchmarksApi, "previewTaskDeletion").mockResolvedValueOnce(preview("only"));
  vi.spyOn(customBenchmarksApi, "deleteTask").mockResolvedValueOnce(undefined as never);
  const user = userEvent.setup();

  const { client } = renderMenu();
  const gone = ownTask().id;
  /** Every read one task version owns, keyed as production keys it. */
  const reads = (taskId: string) => [
    queryKeys.task(taskId),
    queryKeys.taskInspection(taskId, "dev-user"),
    queryKeys.taskManifest(taskId, "dev-user"),
    queryKeys.taskFile(taskId, "instruction.md", "dev-user"),
    queryKeys.taskRuns(taskId, "dev-user"),
    queryKeys.criteria(taskId),
    queryKeys.trials(taskId),
    queryKeys.authoringWorkspace(taskId, "dev-user"),
    queryKeys.previewWorkspace(taskId, "dev-user"),
    queryKeys.launchTask(taskId, "dev-user"),
    queryKeys.activeRun(taskId, "dev-user"),
    queryKeys.skill2envHistory("dev-user", taskId),
    queryKeys.skill2envSharingRequests("dev-user", taskId),
    queryKeys.skill2envSharingTrials("dev-user", taskId, `sha256:${taskId}`),
  ];
  for (const key of [...reads(gone), ...reads("another-task")]) {
    client.setQueryData(key, { seeded: true });
  }
  await openDelete(user);
  await user.click(await screen.findByRole("button", { name: "Delete task" }));

  // Review (Codex, PR 890): `['tasks']` does not reach the version's own reads.
  await vi.waitFor(() => expect(client.getQueryData(queryKeys.task(gone))).toBeUndefined());
  for (const key of reads(gone)) expect(client.getQueryData(key)).toBeUndefined();
  for (const key of reads("another-task")) expect(client.getQueryData(key)).toEqual({ seeded: true });
});
