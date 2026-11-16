import { act, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { BehindFork } from "@/contracts";
import * as customBenchmarksApi from "@/data/custom-benchmarks-client";
import type { CustomBenchmarkMember } from "@/data/custom-benchmarks-client";
import { TEST_TAXONOMY } from "@/data/custom-benchmarks.test-support";
import * as repoSourcesApi from "@/data/repo-sources-client";
import * as identityStore from "@/lib/identity-store";

import { member, renderDetail, serve } from "./custom-benchmark-detail.test-support";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push, replace: vi.fn() }), useSearchParams: () => new URLSearchParams(window.location.search), usePathname: () => window.location.pathname }));
vi.mock("../../../runs/benchmark-runs", () => ({ BenchmarkRuns: () => <p>runs</p> }));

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
  return { ...row, task: { ...row.task, forkOrigin: { version: 1, latestVersion: 2, canUpdate: true } } };
}

/** The behind-forks row the API lists for member `index`. */
function behindFork(index: number): BehindFork {
  const { task } = member(index);
  return { taskId: task.id, org: task.org, name: task.name, fromVersion: 1, toVersion: 2 };
}

it("reads only the summary until Update all is opened, then collects the list before previews", async () => {
  serve([behindMember(1)]);
  let complete!: (rows: readonly BehindFork[]) => void;
  const behind = vi.spyOn(customBenchmarksApi, "fetchBehindForks").mockImplementation(() => new Promise((resolve) => { complete = resolve; }));
  const preview = vi.spyOn(customBenchmarksApi, "fetchForkUpdatePlan").mockResolvedValue({ fromVersion: 1, toVersion: 2, files: [] });
  const user = userEvent.setup();
  renderDetail("runs");

  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  const update = await screen.findByRole("menuitem", { name: "Update all to latest version" });
  expect(behind).not.toHaveBeenCalled();
  await user.click(update);
  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(within(dialog).getByRole("status")).toHaveTextContent("Loading members");
  expect(dialog.querySelector("section")).toHaveFocus();
  expect(within(dialog).getByRole("button", { name: "Close" })).toBeVisible();
  expect(preview).not.toHaveBeenCalled();
  await act(async () => complete([behindFork(1)]));
  expect(await screen.findByText("dev-contributor/task-1-fork")).toBeVisible();
  expect(preview).toHaveBeenCalledTimes(1);
});

it("shows collection failures in the overlay and retries before mounting previews", async () => {
  serve([behindMember(1)]);
  const behind = vi.spyOn(customBenchmarksApi, "fetchBehindForks")
    .mockRejectedValueOnce(new Error("The list could not load"))
    .mockResolvedValueOnce([behindFork(1)]);
  const preview = vi.spyOn(customBenchmarksApi, "fetchForkUpdatePlan").mockResolvedValue({ fromVersion: 1, toVersion: 2, files: [] });
  const user = userEvent.setup();
  renderDetail("runs");
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Update all to latest version" }));

  const dialog = screen.getByRole("dialog", { name: "Update all to latest version" });
  expect(await within(dialog).findByRole("alert")).toHaveTextContent("The list could not load");
  expect(preview).not.toHaveBeenCalled();
  await user.click(within(dialog).getByRole("button", { name: "Retry" }));
  expect(await screen.findByText("dev-contributor/task-1-fork")).toBeVisible();
  expect(behind).toHaveBeenCalledTimes(2);
  expect(preview).toHaveBeenCalledTimes(1);
});

it("cancels a pending collection on Close and recollects a fresh list when reopened", async () => {
  serve([behindMember(1)]);
  let signal: AbortSignal | undefined;
  let complete!: (rows: readonly BehindFork[]) => void;
  const behind = vi.spyOn(customBenchmarksApi, "fetchBehindForks")
    .mockImplementationOnce((_id, pendingSignal) => {
      signal = pendingSignal;
      return new Promise((resolve) => { complete = resolve; });
    })
    .mockResolvedValueOnce([behindFork(2)]);
  const preview = vi.spyOn(customBenchmarksApi, "fetchForkUpdatePlan").mockResolvedValue({ fromVersion: 1, toVersion: 2, files: [] });
  const user = userEvent.setup();
  renderDetail("runs");
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Update all to latest version" }));
  await user.click(screen.getByRole("button", { name: "Close" }));
  expect(signal?.aborted).toBe(true);
  expect(screen.getByRole("button", { name: "Benchmark actions" })).toHaveFocus();
  await act(async () => complete([behindFork(1)]));
  expect(preview).not.toHaveBeenCalled();

  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Update all to latest version" }));
  expect(await screen.findByText("dev-contributor/task-2-fork")).toBeVisible();
  expect(behind).toHaveBeenCalledTimes(2);
  expect(preview).toHaveBeenCalledWith(member(2).task.id, expect.any(AbortSignal));
});

it("recollects on reopening after a completed collection", async () => {
  serve([behindMember(1)]);
  const behind = vi.spyOn(customBenchmarksApi, "fetchBehindForks")
    .mockResolvedValueOnce([behindFork(1)])
    .mockResolvedValueOnce([behindFork(2)]);
  vi.spyOn(customBenchmarksApi, "fetchForkUpdatePlan").mockResolvedValue({ fromVersion: 1, toVersion: 2, files: [] });
  const user = userEvent.setup();
  renderDetail("runs");
  await user.click(await screen.findByRole("button", { name: "Benchmark actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Update all to latest version" }));
  expect(await screen.findByText("dev-contributor/task-1-fork")).toBeVisible();
  await user.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.getByRole("button", { name: "Benchmark actions" })).toHaveFocus();
  await user.click(screen.getByRole("button", { name: "Benchmark actions" }));
  await user.click(await screen.findByRole("menuitem", { name: "Update all to latest version" }));
  expect(await screen.findByText("dev-contributor/task-2-fork")).toBeVisible();
  expect(screen.queryByText("dev-contributor/task-1-fork")).toBeNull();
  expect(behind).toHaveBeenCalledTimes(2);
});
