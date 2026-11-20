import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { BehindFork } from "@/contracts";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { CustomBenchmarkMember } from "@/data/custom-benchmarks-client";
import { customBenchmark, TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as identityStore from "@/lib/identity-store";

import { member, renderDetail, serve } from "./custom-benchmark-detail.test-support";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, replace: vi.fn() }), useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => window.location.pathname }));
vi.mock("../../../runs/benchmark-runs", () => ({ BenchmarkRuns: () => <p>runs</p> }));

const UPDATED = "f0000000-0000-4000-8000-0000000000f3";

beforeEach(() => {
  vi.spyOn(repoSourcesApi, "fetchRepoSources").mockResolvedValue([]);
  vi.spyOn(customBenchmarksApi, "fetchTaxonomyRegistry").mockResolvedValue(TEST_TAXONOMY);
  vi.spyOn(customBenchmarksApi, "fetchBehindForksSummary").mockResolvedValue(true);
  identityStore.setIdentity(identityStore.PRESETS.contributor);
});

afterEach(() => {
  push.mockReset();
  vi.restoreAllMocks();
});

/** Member `index` as a fork its reader may update from origin v1 to v2. */
function behindMember(index: number): CustomBenchmarkMember {
  const row = member(index);
  return {
    ...row,
    task: {
      ...row.task,
      isFork: true,
      contributorId: identityStore.PRESETS.contributor.userId,
      forkOrigin: { version: 1, latestVersion: 2, canUpdate: true },
    },
  };
}

/** The behind-forks row the API lists for member `index`. */
function behindFork(index: number): BehindFork {
  const { task } = member(index);
  return { taskId: task.id, org: task.org, name: task.name, fromVersion: 1, toVersion: 2 };
}

it("offers Update all to the owner while a member is behind, from any tab", async () => {
  serve([behindMember(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "fetchBehindForks").mockResolvedValue([behindFork(1)]);
  vi.spyOn(customBenchmarksApi, "fetchForkUpdatePlan").mockResolvedValue({ fromVersion: 1, toVersion: 2, files: [] });
  const user = userEvent.setup();
  renderDetail("runs");

  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Update all to latest version" }));

  const dialog = await screen.findByRole("dialog", { name: "Update all to latest version" });
  expect(await within(dialog).findByText("dev-contributor/task-1-fork")).toBeVisible();
  expect(within(dialog).queryByText(/task-2-fork/)).toBeNull();
});

it("leaves Update all out while no member is behind", async () => {
  serve([member(1)]);
  const behind = vi.mocked(customBenchmarksApi.fetchBehindForksSummary).mockResolvedValue(false);
  const user = userEvent.setup();
  renderDetail();

  await waitFor(() => expect(behind).toHaveBeenCalled());
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  expect(screen.queryByRole("menuitem", { name: "Update all to latest version" })).toBeNull();
});

it("shows a behind-forks read failure and retries without losing the loaded benchmark", async () => {
  serve([behindMember(1)]);
  const behind = vi
    .mocked(customBenchmarksApi.fetchBehindForksSummary)
    .mockRejectedValueOnce(new Error("Could not check for updates"))
    .mockResolvedValue(true);
  const user = userEvent.setup();
  renderDetail();

  expect(await screen.findByRole("alert")).toHaveTextContent("Could not check for updates");
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  expect(screen.getByRole("link", { name: /task-1-fork/ })).toBeVisible();
  expect(screen.getByRole("heading", { name: "Tuning set" })).toBeVisible();

  await user.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  expect(await screen.findByRole("menuitem", { name: "Update all to latest version" })).toBeVisible();
  expect(behind).toHaveBeenCalledTimes(2);
  expect(screen.getByRole("link", { name: /task-1-fork/ })).toBeVisible();
});

it("asks nothing of a published benchmark only an admin may change", async () => {
  serve([behindMember(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({ taskCount: 1, visibility: "public", locked: true }),
  );
  const behind = vi.spyOn(customBenchmarksApi, "fetchBehindForks").mockResolvedValue([behindFork(1)]);
  renderDetail();

  expect(await screen.findByRole("link", { name: /task-1-fork/ })).toBeVisible();
  expect(behind).not.toHaveBeenCalled();
});

it("keeps the inline Update on rows that have no menu", async () => {
  serve([behindMember(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({ taskCount: 1, visibility: "public", locked: true }),
  );
  renderDetail();

  expect(await screen.findByRole("button", { name: "Update fork" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Actions for task-1-fork" })).toBeNull();
});

it("offers Update fork in a current or behind fork's row menu and stays on the benchmark after save", async () => {
  const current = behindMember(2);
  serve([behindMember(1), { ...current, task: { ...current.task, forkOrigin: null } }, member(3)]);
  vi.spyOn(customBenchmarksApi, "fetchBehindForks").mockResolvedValue([behindFork(1)]);
  const preview = vi.spyOn(customBenchmarksApi, "fetchForkUpdatePlan")
    .mockRejectedValueOnce(new customBenchmarksApi.CustomBenchmarkRequestError("Current", 409, "fork_up_to_date"))
    .mockResolvedValue({ fromVersion: 1, toVersion: 2, files: [] });
  const update = vi
    .spyOn(customBenchmarksApi, "updateFork")
    .mockResolvedValue({ id: UPDATED, version: 2, state: "accepted" });
  const user = userEvent.setup();
  renderDetail();

  await user.click(await screen.findByRole("button", { name: "Actions for task-3-fork" }));
  expect(screen.queryByRole("menuitem", { name: "Update fork" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Update fork" })).toBeNull();
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "Actions for task-2-fork" }));
  await user.click(screen.getByRole("menuitem", { name: "Update fork" }));
  const currentDialog = screen.getByRole("dialog", { name: "Update fork" });
  expect(await within(currentDialog).findByText("This fork is up to date. There’s nothing to update.")).toBeVisible();
  expect(preview).toHaveBeenCalledWith(current.task.id, expect.any(AbortSignal));
  await user.click(within(currentDialog).getByRole("button", { name: "Close" }));
  expect(update).not.toHaveBeenCalled();

  await user.click(screen.getByRole("button", { name: "Actions for task-1-fork" }));
  await user.click(screen.getByRole("menuitem", { name: "Update fork" }));
  const dialog = screen.getByRole("dialog", { name: "Update fork" });
  await user.click(await within(dialog).findByRole("button", { name: "Update to v2" }));

  await waitFor(() => expect(screen.queryByRole("dialog", { name: "Update fork" })).toBeNull());
  expect(update).toHaveBeenCalledWith(member(1).task.id, 2, []);
  expect(push).not.toHaveBeenCalled();
});

// `repoint_members` moves only the owner's benchmarks, so a shared editor gets the fork's
// own inline Update (which opens the new version) instead.
it("keeps the inline Update for a reader who may edit the benchmark but does not own it", async () => {
  serve([behindMember(1)]);
  vi.spyOn(customBenchmarksApi, "fetchCustomBenchmark").mockResolvedValue(
    customBenchmark({ taskCount: 1, ownerId: "dev-reviewer", canEdit: true }),
  );
  vi.spyOn(customBenchmarksApi, "fetchBehindForks").mockResolvedValue([behindFork(1)]);
  const user = userEvent.setup();
  renderDetail();

  await user.click(await screen.findByRole("button", { name: "Actions for task-1-fork" }));
  expect(screen.getByRole("menuitem", { name: "Move to top" })).toBeInTheDocument();
  expect(screen.queryByRole("menuitem", { name: /Update fork/ })).toBeNull();
  await user.keyboard("{Escape}");
  expect(screen.getByRole("button", { name: "Update fork" })).toBeVisible();
});

// An update repoints a member to its new version while an unsaved order still holds the old
// id, which Save order would then post back.
it("holds both updates while the order is unsaved, as Archive is held", async () => {
  serve([behindMember(1), member(2)]);
  vi.spyOn(customBenchmarksApi, "fetchBehindForks").mockResolvedValue([behindFork(1)]);
  const user = userEvent.setup();
  renderDetail();

  await user.click(await screen.findByRole("button", { name: "Move task-1-fork down" }));
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  expect(
    await screen.findByRole("menuitem", { name: "Update all to latest version (save or discard the order first)" }),
  ).toBeDisabled();
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "Actions for task-1-fork" }));
  expect(
    screen.getByRole("menuitem", { name: "Update fork (save or discard the order first)" }),
  ).toBeDisabled();
});
