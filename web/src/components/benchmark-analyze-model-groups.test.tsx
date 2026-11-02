import { BOARD_STATUS, FIRST, groupsResponse, mount } from "./benchmark-analyze.test-support";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, onTestFinished, vi } from "vitest";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";

const SETUP = "22222222-2222-4222-8222-222222222222";
const model = { model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high" };

/** A saved setup as `/model-groups/settings` answers it, with its row id and one group. */
function settings(overrides: Record<string, unknown> = {}) {
  return { settings_id: SETUP, version: "v1", task_ids: [FIRST], archived: false, editable: true, unavailable: false,
    groups: [{ group_id: "33333333-3333-4333-8333-333333333333", name: "Reliable model", ...model, task_version_from: 1, task_version_to: 1, harness_versions: {} }],
    tasks: [{ task_id: FIRST, task_name: "Task A", org: "ge", versions: [1] }], task_versions: [1], harness_versions: {}, models: [model], ...overrides };
}

/** Answer the opening view and settings reads for an owner with a saved model group; other reads as before. */
function withSetup(answer: { audience?: "custom" | "public" | null; settings?: object } = {}) {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: answer.audience === undefined ? "custom" : answer.audience }
    : path.includes("/model-groups/settings") ? answer.settings ?? settings() : groupsResponse(path));
}

/** Every board source a status read named. */
const statusSources = () => vi.mocked(fetchAnalyzeBoardStatus).mock.calls.map(([source]) => source);

it("opens Metrics on the setup's board once the benchmark has a saved model group", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  mount("custom");
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByLabelText("Leaderboard group")).not.toBeInTheDocument();
  expect(await screen.findByText(/when this setup's scores last changed/)).toBeInTheDocument();
});

it("opens Standard from an explicit Standard link without reading the model setup", async () => {
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_grouping=standard");
  withSetup();
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(groupsSummary.groups[0].group_id);
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "true");
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("/model-groups/"))).toBe(false);
  expect(statusSources().every((source) => !("settingsId" in source))).toBe(true);
});

it("shows Standard, saying why, when the setup has no stored board yet", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async (source) => {
    if ("settingsId" in source) throw new CustomBenchmarkRequestError("no statistics stored for this setup yet", 404);
    return BOARD_STATUS as never;
  });
  // The shared mock keeps its implementation across tests; later tests read stored boards again.
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async () => BOARD_STATUS as never); });
  mount("custom");
  expect(await screen.findByText(/Model groups have no stored statistics here yet \(no statistics stored for this setup yet\); showing Standard groups\./)).toBeInTheDocument();
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  await waitFor(() => expect(statusSources()).toContainEqual(expect.objectContaining({ groupId: groupsSummary.groups[0].group_id })));
});

it("shows Standard, saying why, when Model groups is chosen but no group is saved", async () => {
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_grouping=models");
  withSetup({ audience: null, settings: settings({ groups: [] }) });
  mount("custom");
  expect(await screen.findByText("No model groups are saved for this benchmark yet; showing Standard groups.")).toBeInTheDocument();
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  expect(statusSources().every((source) => !("settingsId" in source))).toBe(true);
});

it("follows the dataset audience the Leaderboard chose", async () => {
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_grouping=models&leaderboard_models_audience=public");
  withSetup({ audience: "custom" });
  mount("dataset");
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "dataset", id: FIRST, settingsId: SETUP }));
  const reads = vi.mocked(fetchCustomBenchmarkJson).mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/model-groups/settings"));
  expect(reads.length).toBeGreaterThan(0);
  expect(reads.every((path) => path.endsWith("?kind=public"))).toBe(true);
});

it("writes the grouping it switches to into the URL the Leaderboard reads", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
  await user.click(screen.getByRole("button", { name: "Standard" }));
  expect(new URLSearchParams(window.location.search).get("leaderboard_grouping")).toBe("standard");
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Model groups" }));
  expect(new URLSearchParams(window.location.search).get("leaderboard_grouping")).toBe("models");
  await waitFor(() => expect(screen.queryByLabelText("Leaderboard group")).not.toBeInTheDocument());
});
