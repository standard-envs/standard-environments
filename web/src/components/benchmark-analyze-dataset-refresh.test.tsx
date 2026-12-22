import { DATASET_GROUPS, FIRST, groupsResponse, mount, synced } from "./benchmark-analyze.test-support";
import { act, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchRunGroups } from "@/data/run-groups-client";
import { launchAnalysis, launchComparison } from "@/data/analyses-client";
import { PRESETS } from "@/lib/identity-store";
import { createQueryClient } from "@/lib/query-client";
import { pageReplica, pageRow } from "@/lib/zero-leaderboard-page.test-support";

const group = DATASET_GROUPS.groups[0].group_id;
const page = `/datasets/${FIRST}/leaderboard/groups/${group}/leaderboard?limit=50&offset=0`;
const privateDetail = "unavailable private trial";
const cards = { name: "Outcome and quality" };
const groupingKey = `ge.leaderboard-grouping:${PRESETS.contributor.userId}:dataset:${FIRST}`;
let client: ReturnType<typeof createQueryClient>;

beforeEach(() => {
  vi.useFakeTimers();
  client = createQueryClient();
  localStorage.setItem(groupingKey, JSON.stringify({ mode: "standard", opening: JSON.stringify([null, null]) }));
  window.history.replaceState(null, "", `/?view=analyze&leaderboard_group=${group}`);
});
afterEach(() => { client.clear(); vi.useRealTimers(); });

/** Deliver queued query notifications, advancing the app's retry backoff only when requested. */
async function deliver(ms = 1) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

/** Run the dataset comparison with controlled grouped reads and the application's retry policy. */
async function openMetrics(read: () => Promise<unknown>, groups = DATASET_GROUPS, models?: "empty" | "active") {
  const requests: string[] = [];
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.includes("/leaderboard/groups/")) {
      requests.push(path);
      return read();
    }
    if (path.includes("/model-groups/summary")) return {
      version: "v1", archived: false, editable: false, unavailable: false, task_count: 1, task_ids: [FIRST],
      settings_id: models === "active" ? FIRST : null, groups: models === "active" ? [{
        group_id: FIRST, name: "Saved", model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high",
        task_version_from: 1, task_version_to: 1, harness_versions: {},
      }] : [],
    };
    if (path.includes("/model-groups?")) throw new CustomBenchmarkRequestError("Saved tasks unavailable", 409);
    return groupsResponse(path, groups);
  });
  if (models) localStorage.setItem(groupingKey, JSON.stringify({ mode: "models", opening: JSON.stringify([null, null]) }));
  mount("dataset", client);
  await deliver();
  return requests;
}

/** Use the visible workspace's Refresh action. */
async function refresh() {
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await deliver();
}

it.each([[403, 1], [401, 2], [404, 2], [503, 2]])("explains a settled %i and retries the selected page once", async (status, attempts) => {
  const retry = Promise.withResolvers<unknown>();
  let failed = 0;
  const requests = await openMetrics(async () => {
    if (failed++ < attempts) throw new CustomBenchmarkRequestError(privateDetail, status);
    return retry.promise;
  });
  if (attempts === 2) {
    expect(screen.queryByRole("alert")).toBeNull();
    await deliver(1001);
  }
  expect(requests).toEqual(Array(attempts).fill(page));
  expect(screen.queryByRole("heading", cards)).toBeNull();
  expect(document.body).not.toHaveTextContent(privateDetail);
  expect.soft(screen.queryByRole("alert")?.textContent ?? "").toMatch(/comparison.*Refresh/i);
  await refresh();
  expect(requests).toEqual(Array(attempts + 1).fill(page));
  await refresh();
  expect(requests).toHaveLength(attempts + 1);
  expect(screen.queryByRole("heading", cards)).toBeNull();
  retry.resolve(groupsResponse(page));
  await deliver();
  await deliver();
  expect(screen.getByRole("heading", cards)).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetchRunGroups).not.toHaveBeenCalled();
  expect(launchAnalysis).not.toHaveBeenCalled();
  expect(launchComparison).not.toHaveBeenCalled();
});

/** Refuse a selected group while leaving its list readable. */
async function deny() {
  throw new CustomBenchmarkRequestError(privateDetail, 403);
}

it("retries the implicit first group during a Standard fallback", async () => {
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_models_audience=public");
  const requests = await openMetrics(deny, DATASET_GROUPS, "empty");
  await deliver();
  expect(screen.getByText(/showing Standard groups/)).toBeVisible();
  expect(screen.getByLabelText("Leaderboard group")).toHaveValue(group);
  await refresh();
  expect(requests).toEqual([page, page]);
  expect(screen.getByRole("alert")).toHaveTextContent(/comparison.*Refresh/i);
  expect(fetchRunGroups).not.toHaveBeenCalled();
});

it("keeps a hidden Standard error out of Model groups and its Refresh", async () => {
  const requests = await openMetrics(deny, DATASET_GROUPS, "active");
  await deliver(1001);
  await deliver(1001);
  expect(screen.getByRole("alert")).toHaveTextContent("Saved tasks unavailable");
  await refresh();
  // Model groups is on screen, so the refused Standard page is never requested.
  expect(requests).toEqual([]);
  expect(fetchRunGroups).toHaveBeenCalledTimes(1);
});

it("leaves an unavailable linked group to the selector", async () => {
  const requests = await openMetrics(deny, { ...DATASET_GROUPS, groups: DATASET_GROUPS.groups.slice(1) });
  expect(screen.getByText(/linked group is not available/)).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  await refresh();
  expect(requests).toEqual([page]);
  expect(fetchRunGroups).toHaveBeenCalledTimes(1);
});

it("keeps the candidate Refresh while a first read is pending and once healthy", async () => {
  const pending = Promise.withResolvers<unknown>();
  const requests = await openMetrics(() => pending.promise);
  expect(screen.queryByRole("alert")).toBeNull();
  await refresh();
  expect(requests).toEqual([page]);
  expect(fetchRunGroups).toHaveBeenCalledTimes(1);
  pending.resolve(groupsResponse(page));
  await deliver();
  await deliver();
  expect(screen.getByRole("heading", cards)).toBeVisible();
  await refresh();
  expect(requests).toEqual([page]);
  expect(fetchRunGroups).toHaveBeenCalledTimes(2);
});

it("keeps the board and candidate Refresh when a failed update leaves usable data", async () => {
  let fail = false;
  const requests = await openMetrics(async () => {
    if (fail) throw new CustomBenchmarkRequestError(privateDetail, 503);
    return groupsResponse(page);
  });
  await deliver();
  expect(screen.getByRole("heading", cards)).toBeVisible();
  fail = true;
  void client.invalidateQueries({ queryKey: ["dataset-groups", PRESETS.contributor.userId, FIRST, { groupId: group }] });
  await deliver(1001);
  expect(requests).toEqual([page, page, page]);
  expect(screen.getByRole("heading", cards)).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  await refresh();
  expect(requests).toHaveLength(3);
  expect(fetchRunGroups).toHaveBeenCalledTimes(1);
});

it("leaves SE Analyze Refresh on candidates after a failed Metrics read", async () => {
  const requests = await openMetrics(deny);
  fireEvent.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await deliver();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetchRunGroups).toHaveBeenCalledTimes(1);
  await refresh();
  expect(requests).toEqual([page]);
  expect(fetchRunGroups).toHaveBeenCalledTimes(2);
});

/** A public dataset page stored under its dataset id with the default partition. */
function datasetRow() {
  const { benchmarkId, ...row } = pageRow({ benchmarkId: FIRST, groupId: group, partitionId: "" });
  return { ...row, datasetId: benchmarkId, page: groupsResponse(page) };
}

it.each([403, 503])("honors the reader's access decision when a replica returns after %i", async (status) => {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  const replica = pageReplica(datasetRow);
  synced.zero = replica;
  const recovery = Promise.withResolvers<unknown>();
  let restored = false;
  const requests = await openMetrics(async () => {
    if (!restored) throw new CustomBenchmarkRequestError(privateDetail, status);
    return recovery.promise;
  });
  await deliver();
  expect(screen.getByRole("heading", cards)).toBeVisible();
  expect(requests).toEqual([]);
  act(() => replica.publish(() => undefined));
  await deliver(1001);
  expect(screen.queryByRole("heading", cards)).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent(/comparison.*Refresh/i);
  restored = true;
  act(() => replica.publish(datasetRow));
  await deliver();
  if (status === 403) {
    expect(screen.queryByRole("heading", cards)).toBeNull();
    recovery.resolve(groupsResponse(page));
    await deliver();
  }
  await deliver();
  expect(requests).toEqual([page, page]);
  expect(screen.getByRole("heading", cards)).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetchRunGroups).not.toHaveBeenCalled();
});
