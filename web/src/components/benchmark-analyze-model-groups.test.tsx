import { createHash } from "node:crypto";
import { BOARD_READ, BOARD_STATUS, FIRST, groupsResponse, mount, OWNED_GROUPS_PATH, synced } from "./benchmark-analyze.test-support";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient } from "@tanstack/react-query";
import { expect, it, onTestFinished, vi } from "vitest";
import { CustomBenchmarkRequestError, fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchAnalyzeBoard, fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import { wholePartsDigest } from "@/data/board-parts";
import { fetchAnalyses, fetchAnalysis, fetchAnalysisFile, launchAnalysis } from "@/data/analyses-client";
import { fetchRunGroup } from "@/data/run-groups-client";
import { buildExport } from "@/data/analysis-export";
import { configurationKey } from "@/data/observability";
import { PRESETS } from "@/lib/identity-store";
import { emitChange, FakeSource, installFakeEventSource, markReady, streamSubjects } from "@/lib/live-events.test-support";
import { pageReplica } from "@/lib/zero-leaderboard-page.test-support";
import { modelGroupKey, modelGroupScopes } from "@/data/leaderboard-model-groups";
import { GROUPING_ROWS } from "@/lib/leaderboard-grouping";
import { createQueryClient } from "@/lib/query-client";
import { observeQueryCacheRefusals } from "@/lib/zero-revocation-gate";
import { loads, visitFresh } from "@/test/beacons";
import { markCases } from "@/test/mark-cases";
import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { useQaAnalyzeSelection } from "@/data/task-qa-analyze";
import * as qa from "@/data/task-qa-client";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";

const SETUP = "22222222-2222-4222-8222-222222222222";
const model = { model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high" };

/** A saved setup as `/model-groups/summary` answers it, with its row id and one group. */
function settings(overrides: Record<string, unknown> = {}) {
  return { settings_id: SETUP, task_count: 1, version: "v1", task_ids: [FIRST], archived: false, editable: true, unavailable: false,
    groups: [{ group_id: "33333333-3333-4333-8333-333333333333", name: "Reliable model", ...model, task_version_from: 1, task_version_to: 1, harness_versions: { codex: ["1"] } }],
    tasks: [{ task_id: FIRST, task_name: "Task A", org: "ge", versions: [1] }], task_versions: [1], harness_versions: {}, models: [model], ...overrides };
}

/** Answer the opening view and settings reads for an owner with a saved model group; other reads as before. */
function withSetup(answer: { audience?: "custom" | "public" | null; settings?: object } = {}) {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: answer.audience === undefined ? "custom" : answer.audience, settings_ids: { custom: SETUP } }
    : path.includes("/model-groups/summary") ? answer.settings ?? settings() : /\/leaderboard\/model-groups\?/.test(path) ? modelPage() : groupsResponse(path));
}

const EARLY = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", LATE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
/** The model page as `/leaderboard/model-groups` answers it (`LeaderboardModelRow`): the recorded rows as two saved groups. */
function modelPage() {
  const items = groupPage.items.map((row, i) => ({ ...row, model_group_id: i ? LATE : EARLY, model_group_name: i ? "Late window" : "Early window" }));
  return { ...groupPage, group_id: null, partition_id: null, partitions: [], items, incomplete: [] as typeof items, total: items.length, revision: "sha256:models-revision" };
}

/** The Task QA handoff Analyze saved for this benchmark, or null. */
const handoff = () => JSON.parse(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`) ?? "null");
/** The digest Task QA checks: the sorted trial ids of the rows' graded attempts. */
const digestOf = (rows: typeof groupPage.items) => createHash("sha256").update(JSON.stringify([...new Set(rows.flatMap((row) => row.evidence.map((item) => item.trial_id)))].sort())).digest("hex");

/** Every board source a status read named. */
const statusSources = () => vi.mocked(fetchAnalyzeBoardStatus).mock.calls.map(([source]) => source);

/** The contributor's remembered grouping key for the FIRST owner of *kind*. */
const groupingKey = (kind: "custom" | "dataset") => `ge.leaderboard-grouping:${PRESETS.contributor.userId}:${kind}:${FIRST}`;

/** Record a legacy, unscoped grouping choice. */
const remember = (kind: "custom" | "dataset", mode: "standard" | "models") => localStorage.setItem(groupingKey(kind), mode);

/** Record a choice made after the opening setup was resolved. */
const rememberScoped = (kind: "custom" | "dataset", mode: "standard" | "models", audience: "custom" | null) =>
  localStorage.setItem(groupingKey(kind), JSON.stringify({ mode, opening: JSON.stringify([audience, audience ? SETUP : null]) }));

/** Model Metrics needs no ownership, and SE Analyze can authorize without detail reads. */
it("resolves Model row ownership without detail reads", async () => {
  remember("custom", "models");
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${EARLY}`] }));
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(fetchCustomBenchmarkJson).not.toHaveBeenCalledWith(OWNED_GROUPS_PATH, expect.anything());
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(screen.getAllByText("Analyze control").every((control) => control.getAttribute("data-launchable") === "true")).toBe(true));
  expect(fetchRunGroup).not.toHaveBeenCalled();
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => path === OWNED_GROUPS_PATH)).toHaveLength(1);
});

it("opens Metrics on the setup's board once the benchmark has a saved model group", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  mount("custom");
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByLabelText("Leaderboard group")).not.toBeInTheDocument();
  expect(await screen.findByText(/when this setup's scores last changed/)).toBeInTheDocument();
});

it("draws a published benchmark's saved setup from its shared answer, reading no status or board even on a report event", async () => {
  const { reads } = modelRowsResponses();
  installFakeEventSource();
  onTestFinished(/** Restore EventSource outside these live-reader cases. */ () => { vi.unstubAllGlobals(); });
  remember("custom", "models");
  window.history.replaceState(null, "", "/?view=analyze");
  synced.shared = { status: { board_id: BOARD_STATUS.board_id, judge_board_id: null, computed_at: BOARD_STATUS.computed_at, scores_updating: false, scores_stale: false,
    regrades: BOARD_STATUS.regrades, run_in_progress: false, building: false, judging: null, invented_claims: null },
    parts: [{ part: '["board"]', digest: "g1", content: BOARD_READ.board }], judgeParts: [] };
  mount("custom", new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } }), undefined, true, false, true);
  await waitFor(/** Wait for the subjects the page's reads hold on. */ () => expect(streamSubjects()).toEqual(expect.arrayContaining([RECIPIENT_DEFINITION, `leaderboard:${FIRST}`])));
  await act(/** Acknowledge the stream before the reads it holds start. */ async () => markReady());
  await waitFor(/** The model page starts once its summary answers. */ () => expect(reads.pages).toHaveLength(1));
  expect(await screen.findByRole("region", { name: "Lineup" })).toBeInTheDocument();
  expect(synced.sharedReads).toContain(true);
  await waitFor(/** The board's status read holds on the benchmark's reports. */ () => expect(streamSubjects()).toContain(`benchmark_analyses:${FIRST}`));
  await act(/** Deliver a report filed on the benchmark, then yield to the work it starts. */ async () => {
    emitChange([`benchmark_analyses:${FIRST}`]);
    await new Promise(/** Yield one task. */ (resolve) => setTimeout(resolve));
  });
  expect(fetchAnalyzeBoardStatus).not.toHaveBeenCalled();
  expect(fetchAnalyzeBoard).not.toHaveBeenCalled();
});

/** Opens Model groups with its summary read held back, before any Standard read; returns what lets the summary answer. */
async function holdSummary() {
  remember("custom", "models");
  withSetup();
  const answered = vi.mocked(fetchCustomBenchmarkJson).getMockImplementation()!;
  let settle!: () => void;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path, init) => {
    if (path.includes("/model-groups/summary")) return new Promise((resolve) => { settle = () => resolve(settings()); });
    return answered(path, init);
  });
  mount("custom");
  await waitFor(() => expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true"));
  await waitFor(() => expect(settle).toBeTypeOf("function"));
  return settle;
}

/** How each row of the shared mark table puts the Model groups choice in its state. */
const MARK_STATES: Record<string, () => Promise<void>> = {
  "Model groups choice not settled, Standard rows not read": async () => { await holdSummary(); },
  "Model groups choice settled": async () => {
    const settle = await holdSummary();
    settle();
    await screen.findByText(/when this setup's scores last changed/);
  },
  "REST rows pending, stored page shown": /** Draw the board from Zero alone. */ async () => { holdModelRows(); mount("custom"); await expectBothLineup(); },
  "REST rows pending, no stored page": /** Leave the page waiting on REST. */ async () => {
    const { reads } = holdModelRows("custom", false);
    mount("custom");
    await waitFor(() => expect(reads).toHaveLength(1));
  },
};

it("has an arrangement for every benchmark-analyze-model-groups row of the mark table", () => {
  expect(Object.keys(MARK_STATES).sort()).toEqual(markCases("benchmark-analyze-model-groups").map((row) => row.state).sort());
});

it.each(markCases("benchmark-analyze-model-groups"))("sends $marks page_load with $state", async ({ state, marks }) => {
  visitFresh("/?view=analyze");
  await MARK_STATES[state]!();
  if (marks) await waitFor(() => expect(loads()).toHaveLength(marks));
  else expect(loads()).toEqual([]);
});

it("opens Standard for a choice made under the current model setup", /** Read the opening setup without loading the model summary. */ async () => {
  rememberScoped("custom", "standard", "custom");
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(groupsSummary.groups[0].group_id);
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "true");
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).endsWith("/model-groups/default"))).toBe(true);
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("/model-groups/summary"))).toBe(false);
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
  expect(await screen.findByText("Model group statistics are unavailable here (no statistics stored for this setup yet); showing Standard groups.")).toBeInTheDocument();
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  await waitFor(() => expect(statusSources()).toContainEqual(expect.objectContaining({ groupId: groupsSummary.groups[0].group_id })));
});

it("keeps the Standard fallback, reading no model rows, while a refused setup is asked again", /** Refresh asks a refused setup again; the page waits on that answer under the refusal it holds. */ async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  let answer = true;
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation((source) => !("settingsId" in source) ? Promise.resolve(BOARD_STATUS as never)
    : answer ? Promise.reject(new CustomBenchmarkRequestError("Trials unavailable", 404)) : new Promise(() => {}));
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async () => BOARD_STATUS as never); });
  const user = userEvent.setup();
  mount("custom");
  const note = "Model group statistics are unavailable here (Trials unavailable); showing Standard groups.";
  expect(await screen.findByText(note)).toBeInTheDocument();
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  const setupReads = () => statusSources().filter((source) => "settingsId" in source).length;
  const modelRowReads = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => /\/leaderboard\/model-groups\?/.test(path)).length;
  const [asked, rows] = [setupReads(), modelRowReads()];
  answer = false;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(setupReads()).toBe(asked + 1));
  expect(screen.getByText(note)).toBeInTheDocument();
  expect(screen.queryByText("Loading stored statistics…")).toBeNull();
  expect(modelRowReads()).toBe(rows);
});

it("shows Standard, saying why, when Model groups is chosen but no group is saved", /** A remembered Model groups choice with no saved group falls back to Standard, saying why. */ async () => {
  rememberScoped("custom", "models", null);
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup({ audience: null, settings: settings({ groups: [] }) });
  mount("custom");
  expect(await screen.findByText("No model groups are saved for this benchmark yet; showing Standard groups.")).toBeInTheDocument();
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  expect(statusSources().every((source) => !("settingsId" in source))).toBe(true);
});

/** Open Analyze on both model groups under the app's own retry rule, one group to a page; *calculation* numbers each read's page. */
function openPagedModels(calculation: (read: number) => number) {
  remember("custom", "models");
  window.history.replaceState(null, "", `/?view=analyze&${new URLSearchParams([EARLY, LATE].map((id) => [GROUPING_ROWS.models.field, GROUPING_ROWS.models.rowId(id)]))}`);
  withSetup();
  const answered = vi.mocked(fetchCustomBenchmarkJson).getMockImplementation()!;
  const offsets: number[] = [];
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path, init) => {
    if (!/\/leaderboard\/model-groups\?/.test(path)) return answered(path, init);
    const offset = Number(new URLSearchParams(path.split("?")[1]).get("offset")), page = modelPage();
    offsets.push(offset);
    return { ...page, limit: 1, offset, computed_at: `2026-12-23T18:0${calculation(offsets.length)}:00Z`, items: page.items.slice(offset, offset + 1) };
  });
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { ...client.getDefaultOptions().queries, retryDelay: 0 } });
  mount("custom", client);
  return offsets;
}

it("hands over every model group on the one retry when a rebuild replaces the page between two reads", async () => {
  const offsets = openPagedModels((read) => Math.min(read, 2));
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${EARLY}`, `group:${LATE}`] }));
  expect(offsets).toEqual([0, 1, 0, 1]);
});

it("says the model groups changed, and stops reading, when rebuilds keep replacing the page", async () => {
  const offsets = openPagedModels((read) => read);
  expect(await screen.findByText("The model groups changed while they were loading. Try again.")).toHaveAttribute("role", "alert");
  expect(offsets).toEqual([0, 1, 0, 1]);
  expect(handoff()).toBeNull();
});

/** The fallback's Standard handoff records that Model groups was chosen, so Task QA keeps it under that grouping. */
it("saves the Standard fallback handoff with the Model groups choice it was made under", async () => {
  rememberScoped("custom", "models", null);
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup({ audience: null, settings: settings({ groups: [] }) });
  mount("custom");
  expect(await screen.findByText("No model groups are saved for this benchmark yet; showing Standard groups.")).toBeInTheDocument();
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "standard", preference: "models" }));
});

it("names the dataset, not a benchmark, when Model groups is chosen but no group is saved", /** The fallback note on a dataset names the dataset. */ async () => {
  remember("dataset", "models");
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_models_audience=public");
  withSetup({ audience: "public", settings: settings({ groups: [] }) });
  mount("dataset");
  expect(await screen.findByText("No model groups are saved for this dataset yet; showing Standard groups.")).toBeInTheDocument();
});

it("follows the dataset audience the Leaderboard chose", /** Metrics reads the model setup of the audience the Leaderboard chose. */ async () => {
  remember("dataset", "models");
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_models_audience=public");
  withSetup({ audience: "custom" });
  mount("dataset");
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "dataset", id: FIRST, settingsId: SETUP }));
  const reads = vi.mocked(fetchCustomBenchmarkJson).mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/model-groups/summary"));
  expect(reads.length).toBeGreaterThan(0);
  expect(reads.every((path) => path.endsWith("?kind=public"))).toBe(true);
});

it("remembers the grouping it switches to, which the Leaderboard reads", /** A switch on Metrics is remembered for this viewer and owner, where the Leaderboard reads it. */ async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
  await user.click(screen.getByRole("button", { name: "Standard" }));
  expect(JSON.parse(localStorage.getItem(groupingKey("custom"))!)).toMatchObject({ mode: "standard" });
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Model groups" }));
  expect(JSON.parse(localStorage.getItem(groupingKey("custom"))!)).toMatchObject({ mode: "models" });
  await waitFor(() => expect(screen.queryByLabelText("Leaderboard group")).not.toBeInTheDocument());
});

it("shows Standard, saying why, when the setup's saved tasks are unavailable", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup({ settings: settings({ unavailable: true }) });
  mount("custom");
  expect(await screen.findByText("Model group statistics are unavailable here (its saved tasks include unavailable ones); showing Standard groups.")).toBeInTheDocument();
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  expect(statusSources().every((source) => !("settingsId" in source))).toBe(true);
});

it("reads the model setup again on Refresh after showing Standard for want of a group", /** Refresh reads the settings again, so a group saved since replaces the fallback note. */ async () => {
  rememberScoped("custom", "models", null);
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup({ audience: null, settings: settings({ groups: [] }) });
  const user = userEvent.setup();
  mount("custom");
  expect(await screen.findByText("No model groups are saved for this benchmark yet; showing Standard groups.")).toBeInTheDocument();
  withSetup({ audience: null });
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
  await waitFor(() => expect(screen.queryByText(/showing Standard groups/)).not.toBeInTheDocument());
});

/** SE Analyze follows the grouping too, so its Refresh reads the setup and the model rows again. */
it("reads the model setup again on SE Analyze's Refresh after showing Standard for want of a group", async () => {
  rememberScoped("custom", "models", null);
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup({ audience: null, settings: settings({ groups: [] }) });
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  expect(await screen.findByText("No model groups are saved for this benchmark yet; showing Standard groups.")).toBeInTheDocument();
  withSetup({ audience: null });
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByText("Early window")).toBeInTheDocument();
  expect(screen.queryByText(/showing Standard groups/)).not.toBeInTheDocument();
});

it("exports two groups of one model as two configurations", async () => {
  Object.assign(URL, { createObjectURL: vi.fn(() => "blob:export"), revokeObjectURL: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const [first, other] = BOARD_READ.board.configurations;
  // Two saved groups of one model share its configuration id and identity; only the names differ.
  const second = { ...first, key: other.key, name: "Late window", trial_ids: other.trial_ids, trial_runs: other.trial_runs };
  const board = { ...BOARD_READ, board: { ...BOARD_READ.board, group: { ...BOARD_READ.board.group, kind: "model" }, configurations: [{ ...first, name: "Early window" }, second] } };
  vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => board as never);
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => BOARD_READ as never); });
  // The page names a lineup row by its saved group's id, which the board's rows are matched to by name.
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${EARLY}&model_lineup=group:${LATE}`);
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("button", { name: "Export CSV (2)" }));
  await waitFor(() => expect(buildExport).toHaveBeenCalled());
  const [early, later] = vi.mocked(buildExport).mock.calls.at(-1)![0].map((report) => new Set(report.executions.map(configurationKey)));
  expect([...early].some((key) => later.has(key))).toBe(false);
});

it("keeps the setup's board when a later settings read fails", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const user = userEvent.setup();
  mount("custom", client);
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.includes("/model-groups/summary")) throw new CustomBenchmarkRequestError("temporarily unavailable", 503);
    return path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: { custom: SETUP } } : groupsResponse(path);
  });
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  // The refetch has failed and left the earlier answer in place.
  await waitFor(() => expect(client.getQueryCache().findAll().some((q) => q.queryKey.includes("summary") && q.state.status === "error" && q.state.data !== undefined)).toBe(true));
  expect(screen.queryByText(/showing Standard groups/)).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Leaderboard group")).not.toBeInTheDocument();
});

it("waits for a dataset's saved audience before reading or drawing a model board", /** A dataset's model board waits for its saved audience before any read or drawing. */ async () => {
  remember("dataset", "models");
  window.history.replaceState(null, "", "/?view=analyze");
  // The opening view never answers here, so the page is still deciding which audience to read.
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? new Promise(() => {})
    : path.includes("/model-groups/summary") ? settings() : groupsResponse(path));
  mount("dataset");
  expect(await screen.findByText("Loading stored statistics…")).toBeInTheDocument();
  await new Promise((resolve) => setTimeout(resolve, 50));
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("/model-groups/summary"))).toBe(false);
  expect(screen.queryByText(/this setup's scores last changed/)).not.toBeInTheDocument();
});

it("shows no Standard group notice above a model board", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  // The preserved Standard group is a new, empty one; the setup's groups have rows of their own.
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: { custom: SETUP } }
    : path.includes("/model-groups/summary") ? settings() : path.endsWith("/groups/summary") ? groupsResponse(path) : { ...groupsResponse(path) as object, items: [], incomplete: [], total: 0 });
  mount("custom");
  expect(await screen.findByRole("button", { name: "+ Add run group" })).toBeInTheDocument();
  await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => /\/leaderboard\/model-groups\?/.test(String(path)))).toBe(true));
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => String(path).includes("/leaderboard?"))).toBe(false);
  expect(screen.getByText(/when this setup's scores last changed/)).toBeInTheDocument();
  expect(screen.queryByText("No graded attempts in this group yet.")).not.toBeInTheDocument();
});


it("hands Task QA the model groups ticked in the lineup, with no baseline and no Standard group", async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${LATE}`);
  withSetup();
  mount("custom");
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${LATE}`], revision: "sha256:models-revision", analysis_ids: [] }));
  expect(handoff()).not.toHaveProperty("baseline_id");
  expect(handoff().group_id ?? null).toBeNull();
  expect(handoff().evidence_digest).toBe(digestOf([groupPage.items[1]]));
});

it("hands Task QA the first model group, shown in its panel, when the lineup is empty", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  mount("custom");
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${EARLY}`] }));
  expect(handoff().evidence_digest).toBe(digestOf([groupPage.items[0]]));
});

it("hands Task QA the top model group with graded attempts when the page's first group has none yet", /** A saved group not run yet is a placeholder row with no evidence, which Task QA cannot use. */ async () => {
  const page = modelPage();
  const unrun = { ...page.items[0], mean_score: null, completed_rounds: 0, covered_tasks: 0, pass_at_k: {}, evidence: [] };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: { custom: SETUP } }
    : path.includes("/model-groups/summary") ? settings() : /\/leaderboard\/model-groups\?/.test(path) ? { ...page, items: [unrun, page.items[1]] } : groupsResponse(path));
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${LATE}`] }));
  expect(handoff().evidence_digest).toBe(digestOf([groupPage.items[1]]));
});

it("keeps both removes clicked before the model board redraws", async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${EARLY}&model_lineup=group:${LATE}`);
  withSetup();
  serveModelBoard();
  mount("custom");
  await expectBothLineup();
  const removes = within(screen.getByRole("region", { name: "Lineup" })).getAllByRole("button", { name: /^Remove / });
  synced.heldSearch = window.location.search;
  act(() => { removes.forEach((remove) => { fireEvent.click(remove); }); });
  expect(new URLSearchParams(window.location.search).getAll("model_lineup")).toEqual([""]);
});

it("keeps a row the address still names by its old board key when another is removed", /** The rewrite of an old key has not reached the address. */ async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${EARLY}&model_lineup=group:${LATE}`);
  withSetup();
  serveModelBoard();
  mount("custom");
  await expectBothLineup();
  synced.heldSearch = window.location.search;
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:c${EARLY.slice(0, 8)}&model_lineup=group:${LATE}`);
  fireEvent.click(within(screen.getByRole("region", { name: "Lineup" })).getByRole("button", { name: /Remove .*Late window/ }));
  expect(new URLSearchParams(window.location.search).getAll("model_lineup")).toEqual([`group:${EARLY}`]);
});

/** Serve a stored model board whose rows the setup's two saved groups name, as `modelPage` does. */
function serveModelBoard() {
  // The board names its rows by the saved groups' names, which the page maps to their ids.
  const [first, other] = BOARD_READ.board.configurations;
  const second = { ...first, key: other.key, name: "Late window", trial_ids: other.trial_ids, trial_runs: other.trial_runs };
  const board = { ...BOARD_READ, board: { ...BOARD_READ.board, group: { ...BOARD_READ.board.group, kind: "model" }, configurations: [{ ...first, name: "Early window" }, second] } };
  vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => board as never);
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => BOARD_READ as never); });
}

/** The lineup ticks the Early window group alone. */
async function expectEarlyLineup() {
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(await within(lineup).findByRole("button", { name: /Remove .*Early window/ })).toBeInTheDocument();
  expect(within(lineup).queryByRole("button", { name: /Remove .*Late window/ })).not.toBeInTheDocument();
}

/** The lineup ticks both saved groups. */
async function expectBothLineup() {
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(await within(lineup).findByRole("button", { name: /Remove .*Early window/ })).toBeInTheDocument();
  expect(within(lineup).getByRole("button", { name: /Remove .*Late window/ })).toBeInTheDocument();
}

/** A lineup saved with board keys names each row by `c` and its group id's prefix; it still ticks that group and is rewritten. */
it("reads a lineup saved with the board's keys as those saved groups, and rewrites it", async () => {
  serveModelBoard();
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:c${EARLY.slice(0, 8)}`);
  withSetup();
  mount("custom");
  await expectEarlyLineup();
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("model_lineup")).toEqual([`group:${EARLY}`]));
});

/** Two group ids sharing eight characters widen every board key, taken from the undashed id; such a lineup still reads as all its groups. */
it("reads a widened board-key lineup as every group it names and keeps the URL's fragment", async () => {
  const twin = "aaaaaaaa-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
  const page = modelPage();
  page.items[1] = { ...page.items[1], model_group_id: twin };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: { custom: SETUP } }
    : path.includes("/model-groups/summary") ? settings() : /\/leaderboard\/model-groups\?/.test(path) ? page : groupsResponse(path));
  serveModelBoard();
  /** The nine-character board key `_config_keys` writes for *id* once two group ids share eight characters. */
  const key = (id: string) => `group:c${id.replaceAll("-", "").slice(0, 9)}`;
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=${key(EARLY)}&model_lineup=${key(twin)}#reports`);
  mount("custom");
  await waitFor(() => expect(new URLSearchParams(window.location.search).getAll("model_lineup")).toEqual([`group:${EARLY}`, `group:${twin}`]));
  expect(window.location.hash).toBe("#reports");
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(await within(lineup).findByRole("button", { name: /Remove .*Early window/ })).toBeInTheDocument();
  expect(within(lineup).getByRole("button", { name: /Remove .*Late window/ })).toBeInTheDocument();
});

it("waits for the model page before drawing a model board, and says when it fails", /** The board's rows need the page's group ids, so a failed page read shows its error instead of a board. */ async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: { custom: SETUP } }
    : path.includes("/model-groups/summary") ? settings() : /\/leaderboard\/model-groups\?/.test(path) ? Promise.reject(new Error("Model page read failed")) : groupsResponse(path));
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  expect(await screen.findByText("Model page read failed")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Lineup" })).not.toBeInTheDocument();
});

it("opens a setup's board on every model group while Task QA takes the first", async () => {
  serveModelBoard();
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  mount("custom");
  await expectBothLineup();
  expect(screen.getByRole("button", { name: "Export CSV (2)" })).toBeEnabled();
  expect(screen.getByText(/when this setup's scores last changed\.$/)).toBeInTheDocument();
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${EARLY}`] }));
  expect(new URLSearchParams(window.location.search).has("model_lineup")).toBe(false);
});

it("matches a renamed group to its board row by id while the stored board still shows the old name", /** A rename keeps the group's id, and the board is rebuilt later, so its rows are matched by id. */ async () => {
  const [first, other] = BOARD_READ.board.configurations;
  const second = { ...first, key: other.key, name: "Late window", group_id: LATE, trial_ids: other.trial_ids, trial_runs: other.trial_runs };
  const board = { ...BOARD_READ, board: { ...BOARD_READ.board, group: { ...BOARD_READ.board.group, kind: "model" }, configurations: [{ ...first, name: "Earlier name", group_id: EARLY }, second] } };
  vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => board as never);
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => BOARD_READ as never); });
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${EARLY}`);
  withSetup();
  mount("custom");
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(await within(lineup).findByRole("button", { name: /Remove .*Earlier name/ })).toBeInTheDocument();
  expect(within(lineup).queryByRole("button", { name: /Remove .*Late window/ })).not.toBeInTheDocument();
});

it("opens a dataset's model board on every group, while its SE Analyze still picks and launches one run", /** The default lineup is the board's alone: the run list keeps its one ticked run and its baseline. */ async () => {
  serveModelBoard();
  remember("dataset", "models");
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_models_audience=public");
  withSetup({ audience: "public" });
  const user = userEvent.setup();
  mount("dataset");
  await expectBothLineup();
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  const run = await screen.findByRole("button", { name: "Run SE Analyze (1)" });
  await waitFor(() => expect(run).toBeEnabled());
  expect(screen.getAllByRole("checkbox", { checked: true })).toHaveLength(1);
  expect(screen.getAllByRole("radio", { name: /^Baseline /, checked: true })).toHaveLength(1);
  await user.click(run);
  await waitFor(() => expect(launchAnalysis).toHaveBeenCalledTimes(1));
});

/** Serve the setup's page from Zero, its trials kept apart as the replica holds them, while each REST rows read waits. */
function holdModelRows(kind: "custom" | "dataset" = "custom", stored = true, page = modelPage()) {
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.test");
  serveModelBoard();
  remember(kind, "models");
  const reads: PromiseWithResolvers<object>[] = [];
  withSetup({ audience: kind === "custom" ? "custom" : "public" });
  const answered = vi.mocked(fetchCustomBenchmarkJson).getMockImplementation()!;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(/** Hold each rows read and answer the rest. */ async (path, init) => {
    if (!/\/leaderboard\/model-groups\?/.test(path)) return answered(path, init);
    reads.push(Promise.withResolvers<object>());
    const limit = Number(new URLSearchParams(path.split("?")[1]).get("limit"));
    return reads.at(-1)!.promise.then(/** Cut the rows to the asked limit, as the API does. */ (answer) => ({ ...answer, limit, items: (answer as typeof page).items.slice(0, limit) }));
  });
  /** The literal part name and digest recorded with a saved group. */
  const reference = ({ model_group_id, evidence }: typeof page.items[number]) => ({
    evidence_part: `["pageEvidence", "${SETUP}", "${model_group_id}"]`,
    evidence_digest: createHash("sha256").update(JSON.stringify(evidence)).digest("hex"),
  });
  /** Repeat an unfinished group's reference in incomplete, as the stored Model page does. */
  const parted = (rows: typeof page.items) => rows.map(({ evidence, ...row }) => ({ ...row, evidence_count: evidence.length, ...reference({ ...row, evidence }) }));
  const parts = page.items.map(item => ({ boardId: FIRST, part: reference(item).evidence_part, digest: reference(item).evidence_digest, content: item.evidence }));
  const row = { settingsId: SETUP, page: { ...page, items: parted(page.items), incomplete: parted(page.incomplete), evidence_board_id: FIRST }, pageId: SETUP, pageOrders: {}, scoresUpdating: false, scoresStale: false, computedAt: 1000 };
  const table = kind === "custom" ? "analyze_model_stats" : "analyze_dataset_model_stats";
  const replica = pageReplica(/** Answer only this owner's table. */ (args) => stored && "table" in args && args.table === table ? row : undefined);
  synced.zero = replica;
  return { page, reads, parts, replica, row };
}

it("uses just the first attempted Model group for Task QA without a page GET", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { reads, parts, page } = holdModelRows();
  synced.evidence = [parts[0]];
  mount("custom");
  await expectBothLineup();
  expect(reads).toHaveLength(0);
  await waitFor(() => expect(handoff()).toMatchObject({
    grouping: "models", candidate_ids: [`group:${EARLY}`], evidence_digest: digestOf([page.items[0]]),
  }));
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => path.includes("/model-groups/summary"))).toHaveLength(2));
  expect(reads).toHaveLength(0);
});

it("skips a Model group with no attempts and replaces the checksum when a trial leaves", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const page = modelPage();
  page.items[0] = {...page.items[0], evidence: [], completed_rounds: 0, covered_tasks: 0};
  const { reads, parts, replica, row } = holdModelRows("custom", true, page);
  synced.evidence = [parts[1]];
  mount("custom");
  await waitFor(() => expect(handoff()).toMatchObject({
    candidate_ids: [`group:${LATE}`], evidence_digest: digestOf([page.items[1]]),
  }));
  const content = page.items[1].evidence.slice(1);
  const digest = createHash("sha256").update(JSON.stringify(content)).digest("hex");
  const items = [row.page.items[0], {...row.page.items[1], evidence_count: content.length, evidence_digest: digest}];
  act(() => {
    const changed = {...parts[1], content, digest};
    synced.publishEvidence([changed]);
    replica.publish(() => ({...row, page: {...row.page, items}}));
  });
  await waitFor(() => expect(handoff()).toMatchObject({evidence_digest: digestOf([{...page.items[1], evidence: content}])}));
  expect(reads).toHaveLength(0);
});

it("uses one fallback for an undelivered Model batch while disconnected", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { reads, parts, page, replica } = holdModelRows();
  synced.evidence = [parts[0]];
  mount("custom");
  await expectBothLineup();
  act(() => replica.disconnect());
  expect(reads).toHaveLength(0);
  synced.evidence = undefined;
  fireEvent.click(screen.getByRole("tab", { name: "SE Analyze" }));
  await waitFor(() => expect(reads).toHaveLength(1));
  await act(async () => reads[0].resolve(page));
  await screen.findByRole("row", { name: /Late window/ });
  await drawn(async () => fireEvent.click(screen.getByRole("button", { name: "Refresh" })));
  expect(reads).toHaveLength(1);
});

it("resolves a saved board key against Model groups before asking for just its attempts", async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:c${LATE.slice(0, 8)}`);
  const { reads, parts, page } = holdModelRows();
  synced.evidence = [parts[1]];
  mount("custom");
  await waitFor(() => expect(handoff()).toMatchObject({
    candidate_ids: [`group:${LATE}`], evidence_digest: digestOf([page.items[1]]),
  }));
  expect(new URLSearchParams(location.search).getAll("model_lineup")).toEqual([`group:${LATE}`]);
  expect(reads).toHaveLength(0);
});

it("keeps an empty Model lineup empty, then uses every group once for shared-run reports", async () => {
  window.history.replaceState(null, "", "/?view=analyze&model_lineup=");
  const page = modelPage();
  const [early, late] = page.items;
  late.evidence = [{ ...late.evidence[0], group_id: early.evidence[0].group_id, included: false }];
  late.completed_rounds = 0;
  late.covered_tasks = 1;
  page.incomplete = [late];
  const { reads, parts } = holdModelRows("custom", true, page);
  localStorage.setItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`, JSON.stringify({
    grouping: "models", group_id: null, partition_id: null, revision: page.revision,
    candidate_ids: [`group:${EARLY}`], analysis_ids: [], evidence_digest: digestOf([early]), preference: "models",
  }));
  synced.evidence = [];
  mount("custom");
  await screen.findByRole("region", { name: "Lineup" });
  expect(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}`)).toBe("");
  expect(reads).toHaveLength(0);
  act(() => synced.publishEvidence([...parts].reverse()));
  fireEvent.click(screen.getByRole("tab", { name: "SE Analyze" }));
  const controls = await screen.findAllByText("Analyze control");
  expect(controls.map(control => JSON.parse(control.getAttribute("data-target")!))).toEqual(
    [early, late].map(row => ({kind: "jobs", jobIds: [row.evidence[0].job_id], trialIds: row.evidence.map(item => item.trial_id).sort()})));
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => path.includes("/model-groups/summary"))).toHaveLength(2));
  expect(reads).toHaveLength(0);
});

it.each([403, 404])("retires a Model report on partial evidence loss and waits out a %i", async status => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { reads, parts, page, replica } = holdModelRows();
  synced.evidence = parts;
  mount("custom");
  await expectBothLineup();
  fireEvent.click(screen.getByRole("tab", { name: "SE Analyze" }));
  const href = await openLateModelReport();
  act(() => replica.disconnect());
  expect(screen.getByRole("link", { name: "Open complete SE Analyze report" })).toHaveAttribute("href", href);
  act(() => replica.reconnect());
  expect(reads).toHaveLength(0);
  act(() => synced.publishEvidence(parts.slice(1)));
  expect(shownModelRow("Late window")).toBeNull();
  expect(screen.queryByRole("heading", { name: "Late window" })).toBeNull();
  await waitFor(() => expect(reads).toHaveLength(1));
  await drawn(async () => reads[0].reject(new CustomBenchmarkRequestError("Access refused", status)));
  act(() => synced.publishEvidence(parts));
  expect(shownModelRow("Late window")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(reads).toHaveLength(2));
  expect(shownModelRow("Late window")).toBeNull();
  await act(async () => reads[1].resolve(page));
  await waitFor(() => expect(shownModelRow("Late window")).toBeInTheDocument());
  expect(screen.queryByRole("heading", { name: "Late window" })).toBeNull();
});

it("keeps an unavailable Model setup hidden when evidence arrives during a 409 retry", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { reads, parts, page } = holdModelRows();
  mount("custom");
  await expectBothLineup();
  await drawn(async () => reads[0].reject(new CustomBenchmarkRequestError("Unavailable tasks", 409)));
  await screen.findByText("Unavailable tasks");
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(reads).toHaveLength(2));
  act(() => synced.publishEvidence(parts));
  expect(screen.queryByRole("region", { name: "Lineup" })).toBeNull();
  await act(async () => reads[1].resolve(page));
  await expectBothLineup();
});

it.each([false, true])("withdraws the Model board and waits for one REST retry on return (Refresh in flight: %s)", async refreshing => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { reads, parts, page, replica, row } = holdModelRows();
  synced.evidence = parts;
  mount("custom");
  await expectBothLineup();
  expect(reads).toHaveLength(0);
  act(() => replica.publish(() => undefined));
  expect(screen.queryByRole("region", { name: "Lineup" })).toBeNull();
  await waitFor(() => expect(reads).toHaveLength(1));
  await drawn(async () => reads[0].reject(new CustomBenchmarkRequestError("Access refused", 401)));
  if (refreshing) {
    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(reads).toHaveLength(2));
  }
  await drawn(async () => replica.publish(() => row));
  expect(reads).toHaveLength(2);
  expect(screen.queryByRole("region", { name: "Lineup" })).toBeNull();
  await act(async () => reads[1].resolve(page));
  await expectBothLineup();
});

it.each(["custom", "dataset"] as const)("draws a %s's model board from its stored page while the REST rows are pending", /** Only a custom benchmark hands its rows' trials to Task QA. */ async (kind) => {
  window.history.replaceState(null, "", `/?view=analyze${kind === "dataset" ? "&leaderboard_models_audience=public" : ""}`);
  const { page, reads } = holdModelRows(kind);
  mount(kind);
  await expectBothLineup();
  expect(screen.queryByText("Loading stored statistics…")).not.toBeInTheDocument();
  expect(reads).toHaveLength(1);
  expect(handoff()).toBeNull();
  await act(async () => reads[0]!.resolve(page));
  if (kind === "custom") await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${EARLY}`], evidence_digest: digestOf([groupPage.items[0]]) }));
  await expectBothLineup();
  if (kind === "dataset") expect(handoff()).toBeNull();
  if (kind === "dataset") expect(localStorage.getItem(`ge.task-qa-analyze:dev-contributor:${FIRST}:pending`)).toBeNull();
  expect(reads).toHaveLength(1);
});

/** Task QA's own handoff reader under Model groups, mounted in Analyze's place. */
function QaSelection() {
  const read = useQaAnalyzeSelection("dev-contributor", FIRST, true, true);
  return <>
    <output>{!read.selected ? "None" : read.error?.message ?? (read.isPending ? "Resolving" : "Preview")}</output>
    {read.error && <button onClick={/** Ask for the rows again. */ () => void read.refetch()}>Retry</button>}
  </>;
}

/** Change the lineup over the stored page if *change* does, then open Task QA before Analyze's REST rows arrive. */
async function openQaEarly(page = modelPage(), change?: () => void) {
  const { reads } = holdModelRows("custom", true, page);
  const preview = vi.spyOn(qa, "qaRequest").mockResolvedValue({ task_ids: [], group_ids: [], job_ids: [], analysis_ids: [], editable_paths: [] });
  const view = mount("custom");
  await expectBothLineup();
  change?.();
  expect(reads).toHaveLength(1);
  view.rerender(<QaSelection />);
  await waitFor(/** Task QA asks for the rows itself. */ () => expect(reads).toHaveLength(2));
  expect(screen.getByText("Resolving")).toBeInTheDocument();
  expect(preview).not.toHaveBeenCalled();
  return { reads, preview };
}

/** The request Task QA sends for these saved groups and graded rows. */
const modelRequest = (groups: string[], rows: typeof groupPage.items) => [`/benchmarks/${FIRST}/analyze-context`, "POST", { grouping: "models", group_id: null, partition_id: null,
  revision: "sha256:models-revision", candidate_ids: groups.map((id) => `group:${id}`), analysis_ids: [], evidence_digest: digestOf(rows) }, expect.any(AbortSignal)];

/** The page with its first saved group not run yet, listed again in `incomplete` as the server does. */
function unrunPage() {
  const page = modelPage();
  const unrun = { ...page.items[0], mean_score: null as never, completed_rounds: 0, covered_tasks: 0, evidence: [] };
  return { ...page, items: [page.items[1], unrun], incomplete: [unrun] as never[] };
}

it("hands Task QA the lineup changed over the stored model page when Analyze closes before the REST rows", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const page = modelPage();
  const { reads, preview } = await openQaEarly(page, /** Take the first group off. */ () => fireEvent.click(screen.getByRole("button", { name: /Remove .*Early window/ })));
  await act(async () => reads[1]!.resolve(page));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(...modelRequest([LATE], [groupPage.items[1]]));
  expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${LATE}`] });
});

it("hands Task QA the first model group with graded attempts when Analyze closes before the REST rows", /** The stored page counts each group's attempts, so its default skips a group not run yet as the REST rows do. */ async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const page = unrunPage();
  page.items.reverse();
  const { reads, preview } = await openQaEarly(page);
  await act(async () => reads[1]!.resolve(page));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(...modelRequest([LATE], [groupPage.items[1]]));
});

it("keeps a ticked model group with no attempts in the handoff Task QA finishes", /** Analyze's own handoff keeps it too, and the server adds nothing for it. */ async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${EARLY}&model_lineup=group:${LATE}`);
  const page = unrunPage();
  const { reads, preview } = await openQaEarly(page);
  await act(async () => reads[1]!.resolve(page));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(...modelRequest([EARLY, LATE], [groupPage.items[1]]));
});

it.each([
  ["another revision", { revision: "sha256:later" }],
  ["a building page", { building: true }],
  ["a group missing", { items: modelPage().items.slice(1), total: 1 }],
  ["fewer attempts than it counts", { items: modelPage().items.map((row) => ({ ...row, evidence_count: row.evidence.length + 1 })) }],
])("leaves an early model handoff unresolved when Task QA reads %s", async (_label, change) => {
  window.history.replaceState(null, "", "/?view=analyze");
  const page = modelPage();
  const { reads, preview } = await openQaEarly(page);
  await act(async () => reads[1]!.resolve({ ...page, ...change }));
  expect(await screen.findByText("Open Analyze to resolve the selected model groups.")).toBeInTheDocument();
  expect(preview).not.toHaveBeenCalled();
  expect(handoff()).toBeNull();
});

it("shows Task QA's refused read of an early model handoff, and asks again on Retry", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const page = modelPage();
  const { reads, preview } = await openQaEarly(page);
  await act(async () => reads[1]!.reject(new CustomBenchmarkRequestError("Refused", 403)));
  await screen.findByText("Refused");
  expect(preview).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  await waitFor(() => expect(reads).toHaveLength(3));
  await act(async () => reads[2]!.resolve(page));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(...modelRequest([EARLY], [groupPage.items[0]]));
});

it("keeps a saved lineup over the stored page, and hands Task QA its trials once REST answers", /** The lineup was saved with the board's key, which the stored page's names resolve. */ async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:c${LATE.slice(0, 8)}`);
  const { page, reads } = holdModelRows();
  mount("custom");
  const lineup = await screen.findByRole("region", { name: "Lineup" });
  expect(await within(lineup).findByRole("button", { name: /Remove .*Late window/ })).toBeInTheDocument();
  expect(within(lineup).queryByRole("button", { name: /Remove .*Early window/ })).not.toBeInTheDocument();
  expect(screen.queryByText(/Load the remaining pages/)).not.toBeInTheDocument();
  expect(handoff()).toBeNull();
  await act(async () => reads[0]!.resolve(page));
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${LATE}`], evidence_digest: digestOf([groupPage.items[1]]) }));
});

/** Fifty-one saved groups with the late one last, *finished* or listed again in `incomplete` as the server does. */
function fiftyOneGroups(finished: boolean) {
  const page = modelPage();
  const [early, late] = page.items;
  const last = finished ? late : { ...late, completed_rounds: 0, covered_tasks: late.task_count - 1 };
  const between = Array.from({ length: 49 }, (_, i) => ({ ...early, model_group_id: `cccccccc-cccc-4ccc-8ccc-${String(i).padStart(12, "0")}`, model_group_name: `Between ${i}` }));
  return { ...page, total: 51, items: [early, ...between, last], incomplete: (finished ? [] : [last]) as never[] };
}

it("says a saved lineup is unresolved while the model rows load when the stored page lacks its group", async () => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${SETUP}`);
  const { page, reads } = holdModelRows();
  mount("custom");
  await screen.findByRole("region", { name: "Lineup" });
  expect(screen.getByText(/Load the remaining pages/)).toBeInTheDocument();
  await act(async () => reads[0]!.resolve(page));
  await waitFor(() => expect(screen.queryByText(/Load the remaining pages/)).not.toBeInTheDocument());
});

it.each([["finished", true], ["unfinished", false]] as const)("hands Task QA a saved lineup's %s 51st group", async (_label, finished) => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${LATE}`);
  const { page, reads } = holdModelRows("custom", true, fiftyOneGroups(finished));
  mount("custom");
  await screen.findByRole("region", { name: "Lineup" });
  expect(screen.queryByText(/Load the remaining pages/)).not.toBeInTheDocument();
  await act(async () => reads[0]!.resolve(page));
  await waitFor(() => expect(handoff()).toMatchObject({ grouping: "models", candidate_ids: [`group:${LATE}`], evidence_digest: digestOf([groupPage.items[1]]) }));
  expect(screen.queryByText(/Load the remaining pages/)).not.toBeInTheDocument();
});

it.each([["finished", true], ["unfinished", false]] as const)("hands Task QA a %s 51st group when Analyze closes before the REST rows", async (_label, finished) => {
  window.history.replaceState(null, "", `/?view=analyze&model_lineup=group:${EARLY}&model_lineup=group:${LATE}`);
  const page = fiftyOneGroups(finished);
  const { reads, preview } = await openQaEarly(page);
  await act(async () => reads[1]!.resolve(page));
  await screen.findByText("Preview");
  expect(preview).toHaveBeenCalledExactlyOnceWith(...modelRequest([EARLY, LATE], groupPage.items.slice(0, 2)));
});

it("waits for the REST rows when the reader has no stored model page", /** Zero answers that it holds no page. */ async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { page, reads } = holdModelRows("custom", false);
  mount("custom");
  await waitFor(() => expect(reads).toHaveLength(1));
  await drawn(/** Let Zero's answer arrive. */ () => Promise.resolve());
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Lineup" })).not.toBeInTheDocument();
  await act(async () => reads[0]!.resolve(page));
  await expectBothLineup();
});

it("keeps the stored model page hidden after the Leaderboard tab's read of it was refused", /** Zero can still hold a page REST refused; Analyze's own REST answer shows it again. */ async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { page, reads } = holdModelRows();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  observeQueryCacheRefusals(client);
  const scope = modelGroupScopes.page(modelGroupKey("custom", PRESETS.contributor.userId, FIRST, "custom"));
  await client.fetchQuery({ queryKey: [...scope, { offset: 0 }], queryFn: /** Refuse the page. */ () => Promise.reject(new CustomBenchmarkRequestError("Refused", 403)) }).catch(/** The refusal is the arrangement. */ () => undefined);
  mount("custom", client);
  await waitFor(() => expect(reads).toHaveLength(1));
  await drawn(/** Let the stored page and its board arrive. */ () => Promise.resolve());
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Lineup" })).not.toBeInTheDocument();
  await act(async () => reads[0]!.resolve(page));
  await expectBothLineup();
});

it("hides the stored model page once REST refuses the rows, also while they are asked for again", /** A second ask is pending again, which alone would show the stored page. */ async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  const { page, reads } = holdModelRows();
  mount("custom");
  await expectBothLineup();
  await act(async () => reads[0]!.reject(new CustomBenchmarkRequestError("Rows refused", 409)));
  expect(await screen.findByText("Rows refused")).toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "Lineup" })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(reads).toHaveLength(2));
  expect(screen.queryByRole("region", { name: "Lineup" })).not.toBeInTheDocument();
  await act(async () => reads[1]!.resolve(page));
  await expectBothLineup();
});

it("lists the model groups on the SE Analyze tab under Model groups, with the grouping switch", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  expect(await screen.findByText("Early window")).toBeInTheDocument();
  expect(screen.getByText("Late window")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByLabelText("Leaderboard group")).not.toBeInTheDocument();
});

const RECIPIENT_DEFINITION = `comparison_definition:${FIRST}:${PRESETS.contributor.userId}`;
const PUBLIC_DEFINITION = `comparison_definition:${FIRST}`;
const RENAMED_MODEL = "Renamed early window";

/** Serve a versioned rename of two saved groups under the same setup id. */
function modelRowsResponses(audience: "custom" | "public" = "custom") {
  const original = modelPage();
  const renamed = { ...original, revision: "sha256:renamed-models", items: original.items.map(
    /** Rename only the first saved group. */ (row, i) => i ? row : { ...row, model_group_name: RENAMED_MODEL },
  ) };
  const originalSetup = settings();
  const definitions = original.items.map(/** Give the summary the same saved ids as the score page. */ (row) => ({
    ...originalSetup.groups[0]!, group_id: row.model_group_id, name: row.model_group_name,
  }));
  let summary = { ...originalSetup, groups: definitions };
  let readPage: () => object | Promise<object> = /** Answer the initial stored page. */ () => original;
  const reads = { summary: 0, pages: [] as string[] };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(/** Route the live reader through the real client schemas. */ async (path) => {
    if (path.endsWith("/model-groups/default")) return { audience, settings_ids: { [audience]: SETUP } };
    if (path.includes("/model-groups/summary")) {
      reads.summary += 1;
      return summary;
    }
    if (/\/leaderboard\/model-groups\?/.test(path)) {
      reads.pages.push(path);
      return readPage();
    }
    return groupsResponse(path);
  });
  return {
    reads, original,
    /** Save the rename, optionally holding the response while its build finishes. */
    rename(nextPage: () => object | Promise<object> = /** Serve the stored rename. */ () => renamed) {
      summary = { ...summary, version: "v2", groups: [{ ...definitions[0]!, name: RENAMED_MODEL }, definitions[1]!] };
      readPage = nextPage;
    },
    /** Save the remaining group and serve the rebuilt single-row page. */
    removeLate() {
      summary = { ...summary, version: "without-late", groups: [definitions[0]!] };
      readPage = /** Serve the same setup after the Late group was deleted. */ () => ({
        ...original, items: [original.items[0]!], total: 1, revision: "sha256:without-late",
      });
    },
  };
}

/** Switch the real reader to the named Model surface with an open live stream. */
async function openLiveModelRows(kind: "custom" | "dataset", subject: string) {
  installFakeEventSource();
  onTestFinished(/** Restore EventSource outside these live-reader cases. */ () => { vi.unstubAllGlobals(); });
  remember(kind, "models");
  window.history.replaceState(null, "", `/?view=analyze${kind === "dataset" ? `&leaderboard_models_audience=${subject === PUBLIC_DEFINITION ? "public" : "custom"}` : ""}`);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } });
  mount(kind, client, undefined, true);
  if (kind === "custom") await userEvent.setup().click(await screen.findByRole("tab", { name: "SE Analyze" }));
  await waitFor(/** Wait for the reader's live subscription. */ () => expect(streamSubjects()).toContain(subject));
  await act(/** Acknowledge the stream before delivering any future frame. */ async () => markReady());
  return client;
}

/** Standard comparison reads on either surface: the summary, the dataset group list, a custom page, or a dataset group page. */
function standardReads() {
  return vi.mocked(fetchCustomBenchmarkJson).mock.calls.map(([path]) => String(path)).filter((path) => path.endsWith("/leaderboard/groups/summary") || path.endsWith("/leaderboard/groups") || /\/leaderboard\?/.test(path) || /\/leaderboard\/groups\/[^/]+\/leaderboard/.test(path));
}

/** Model groups is on screen, so neither the Standard summary nor its page is read. */
it("reads no Standard summary or page on a cold Model groups load", async () => {
  withSetup();
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  await waitFor(() => expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true"));
  await screen.findByText(/when this setup's scores last changed/);
  expect(standardReads()).toEqual([]);
});

/** Closing and opening Analyze again stays on the model board without a Standard read. */
it("reads no Standard summary or page when Analyze reopens on Model groups", async () => {
  withSetup();
  window.history.replaceState(null, "", "/?view=analyze");
  const view = mount("custom");
  await screen.findByText(/when this setup's scores last changed/);
  view.unmount();
  mount("custom");
  await screen.findByText(/when this setup's scores last changed/);
  expect(standardReads()).toEqual([]);
});

/** The opening answer has not arrived, so the page has not chosen a grouping yet. */
it("reads no Standard summary or page while the opening choice is delayed", async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation((path) => path.endsWith("/model-groups/default") ? new Promise(() => {}) : Promise.resolve(groupsResponse(path)));
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  expect(await screen.findByText("Loading stored statistics…")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "false");
  expect(standardReads()).toEqual([]);
});

/** Model groups is chosen and its summary has not answered, so the Standard page stays unread. */
it("reads no Standard page while the model summary is delayed", async () => {
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: { custom: SETUP } }
    : path.includes("/model-groups/summary") ? new Promise(() => {}) : groupsResponse(path));
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom");
  await waitFor(() => expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true"));
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
  expect(standardReads()).toEqual([]);
});

/** A fallback has no model board, so the Standard summary and page start then. */
it("reads the Standard summary and page when the setup has no stored board", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async (source) => {
    if ("settingsId" in source) throw new CustomBenchmarkRequestError("no statistics stored for this setup yet", 404);
    return BOARD_STATUS as never;
  });
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async () => BOARD_STATUS as never); });
  mount("custom");
  expect(await screen.findByText(/showing Standard groups/)).toBeInTheDocument();
  await waitFor(() => expect(standardReads().some((path) => path.endsWith("/leaderboard/groups/summary"))).toBe(true));
  await waitFor(() => expect(standardReads().some((path) => /\/leaderboard\?/.test(path))).toBe(true));
});

/** A click on Standard leaves the model board and starts the Standard reads. */
it("reads the Standard summary and page after switching from Model groups", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await screen.findByText(/when this setup's scores last changed/);
  expect(standardReads()).toEqual([]);
  await user.click(screen.getByRole("button", { name: "Standard" }));
  expect(await screen.findByLabelText("Leaderboard group")).toBeInTheDocument();
  await waitFor(() => expect(standardReads().some((path) => /\/leaderboard\?/.test(path))).toBe(true));
});

/** A Standard choice made under this setup opens on its saved group. */
it("opens a saved Standard group from the address on a Standard choice", async () => {
  rememberScoped("custom", "standard", "custom");
  const saved = groupsSummary.groups[0].group_id;
  window.history.replaceState(null, "", `/?view=analyze&leaderboard_group=${saved}`);
  withSetup();
  mount("custom");
  expect(await screen.findByLabelText("Leaderboard group")).toHaveValue(saved);
  await waitFor(() => expect(standardReads().some((path) => path.includes(`group_id=${saved}`))).toBe(true));
});

/** The dataset group list ends at `/leaderboard/groups`, so a counter that skips that exact path misses it. */
it("counts the dataset group list and its page after a Standard switch, and neither under Model groups", async () => {
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_models_audience=public");
  withSetup({ audience: "public" });
  const user = userEvent.setup();
  mount("dataset");
  await screen.findByText(/when this setup's scores last changed/);
  expect(standardReads()).toEqual([]);
  await user.click(screen.getByRole("button", { name: "Standard" }));
  await waitFor(() => expect(standardReads().some((path) => path.endsWith("/leaderboard/groups"))).toBe(true));
  await waitFor(() => expect(standardReads().some((path) => /\/leaderboard\/groups\/[^/]+\/leaderboard/.test(path))).toBe(true));
});

/** A shown model board that is then refused starts the Standard reads, and a recovered board stops them. */
it("reads Standard after a shown model board is refused, and stops after it recovers", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  withSetup();
  let refuse = false;
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async (source) => {
    if ("settingsId" in source && refuse) throw new CustomBenchmarkRequestError("Trials unavailable", 404);
    return BOARD_STATUS as never;
  });
  onTestFinished(() => { vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async () => BOARD_STATUS as never); });
  const user = userEvent.setup();
  mount("custom");
  await screen.findByText(/when this setup's scores last changed/);
  expect(standardReads()).toEqual([]);
  refuse = true;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await screen.findByText(/showing Standard groups/)).toBeInTheDocument();
  await waitFor(() => expect(standardReads().some((path) => path.endsWith("/leaderboard/groups/summary"))).toBe(true));
  refuse = false;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(screen.queryByText(/showing Standard groups/)).not.toBeInTheDocument());
  await screen.findByText(/when this setup's scores last changed/);
  const recovered = standardReads().length;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await screen.findByText(/when this setup's scores last changed/);
  expect(standardReads()).toHaveLength(recovered);
});

/** A live definition notice refreshes the model page and starts no Standard read. */
it("refreshes model rows from a definition notice without a Standard read", async () => {
  const { reads } = modelRowsResponses();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await waitFor(() => expect(reads.pages).toHaveLength(1));
  expect(standardReads()).toEqual([]);
  await act(async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(() => expect(reads.pages).toHaveLength(2));
  expect(standardReads()).toEqual([]);
});

it("reads a cold Analyze load's model summary and page once each, and no Standard summary, after the stream is ready", async () => {
  const { reads } = modelRowsResponses();
  installFakeEventSource();
  onTestFinished(/** Restore EventSource outside these live-reader cases. */ () => { vi.unstubAllGlobals(); });
  remember("custom", "models");
  window.history.replaceState(null, "", "/?view=analyze");
  mount("custom", new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } }), undefined, true);
  const groupSummaries = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.filter(([path]) => path.endsWith("/leaderboard/groups/summary")).length;
  await waitFor(/** The stream opened at mount asks for the model page's subjects too. */ () => expect(streamSubjects()).toEqual(expect.arrayContaining([RECIPIENT_DEFINITION, `leaderboard:${FIRST}`])));
  expect([reads.summary, groupSummaries(), reads.pages.length]).toEqual([0, 0, 0]);
  await act(/** The stream now hears every subject the three reads wait on. */ async () => markReady());
  await waitFor(/** The model page starts once its summary answers. */ () => expect(reads.pages).toHaveLength(1));
  await screen.findByText(/when this setup's scores last changed/);
  await act(/** A second ready on the same stream hears nothing new. */ async () => markReady());
  expect([reads.summary, groupSummaries(), reads.pages.length]).toEqual([1, 0, 1]);
});

/** Read a visible row label from the table, including while it is Building. */
function shownModelRow(name: string) {
  const table = screen.queryByRole("table", { name: "Model rows" });
  return table ? within(table).queryByText(name) : null;
}

/** Open Late window's ready report using the row's real controls. */
async function openLateModelReport() {
  const late = await screen.findByRole("row", { name: /Late window/ });
  await userEvent.setup().click(await within(late).findByRole("button", { name: "View analysis" }));
  const report = await screen.findByRole("link", { name: "Open complete SE Analyze report" });
  expect(screen.getByRole("heading", { name: "Late window" })).toBeInTheDocument();
  return report.getAttribute("href");
}

it("replaces a settled Analyze row on a saved definition for the same setup", /** A cross-tab rename must replace the visible row without a refresh or remount. */ async () => {
  const { reads, rename } = modelRowsResponses();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await waitFor(/** Wait for the original Model page. */ () => expect(shownModelRow("Early window")).toBeInTheDocument());
  expect(shownModelRow("Late window")).toBeInTheDocument();
  const before = { summary: reads.summary, pages: reads.pages.length };
  rename();

  const unrelated = [`comparison_definition:${SETUP}:${PRESETS.contributor.userId}`, `comparison_definition:${FIRST}:another-account`];
  for (const subject of unrelated) {
    await act(/** Deliver a frame for another owner or recipient. */ async () => emitChange([subject]));
    expect(shownModelRow("Early window")).toBeInTheDocument();
    expect(shownModelRow("Late window")).toBeInTheDocument();
    expect(shownModelRow(RENAMED_MODEL)).toBeNull();
    expect(reads.pages).toHaveLength(before.pages);
  }

  await act(/** Deliver the same-setup definition notice. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the summary after the definition notice. */ () => expect(reads.summary).toBe(before.summary + 1));
  await waitFor(/** Confirm the settled page replaced the old row. */ () => expect(shownModelRow("Early window"), "ANALYZE_MODEL_ROWS_DEFINITION").toBeNull());
  expect(shownModelRow(RENAMED_MODEL)).toBeInTheDocument();
  expect(shownModelRow("Late window")).toBeInTheDocument();
  expect(reads.pages).toHaveLength(before.pages + 1);
});

it("shows rebuilt Analyze rows when completion precedes the Building response", /** A completion frame must survive a pending page read. */ async () => {
  const { reads, original, rename } = modelRowsResponses();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await waitFor(/** Wait for the stored page before holding a reread. */ () => expect(shownModelRow("Early window")).toBeInTheDocument());
  const before = reads.pages.length;
  const pending = Promise.withResolvers<object>();
  rename(/** Hold the first post-save response, which already saw the mark. */ () => pending.promise);
  try {
    await act(/** Start the definition read. */ async () => emitChange([RECIPIENT_DEFINITION]));
    await waitFor(/** Wait for the pending definition read to start. */ () => expect(reads.pages).toHaveLength(before + 1));
    expect(shownModelRow("Early window")).toBeInTheDocument();
    rename();
    await act(/** Deliver the worker's completion before the first response resolves. */ async () => emitChange([`leaderboard:${FIRST}`]));
  } finally {
    await act(/** Release the real Building response shape, even on assertion failure. */ async () => pending.resolve({
      ...original, items: [], total: 0, revision: "", building: true,
    }));
  }
  await waitFor(/** Check the completion reached the visible row. */ () => expect(shownModelRow(RENAMED_MODEL), "ANALYZE_MODEL_ROWS_REBUILT").not.toBeNull());
  expect(shownModelRow("Early window")).toBeNull();
  expect(reads.pages).toHaveLength(before + 2);
});

it("waits for a change after a Model rows refusal", /** An HTTP refusal stays visible until a new build can change the answer. */ async () => {
  const { reads, rename } = modelRowsResponses();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await waitFor(/** Wait for the page before introducing a refusal. */ () => expect(shownModelRow("Early window")).toBeInTheDocument());
  const before = reads.pages.length;
  const unavailable = "The saved Model groups include tasks this benchmark no longer has.";
  rename(/** Answer the same 409 on any read of the unavailable setup. */ () => {
    throw new CustomBenchmarkRequestError(unavailable, 409);
  });

  const completion = `leaderboard:${FIRST}`;
  await act(/** Let the changed page first report its refusal. */ async () => emitChange([completion]));
  expect(await screen.findByText(unavailable)).toBeInTheDocument();
  expect(reads.pages).toHaveLength(before + 1);
  const stream = FakeSource.instances.filter(/** Select the stream mounted for this view. */ (source) => !source.closed).at(-1)!;
  await act(/** A heartbeat carries no change to the refused setup. */ async () => stream.emit("heartbeat"));
  expect(reads.pages.length, "ANALYZE_MODEL_ROWS_REFUSAL_HEARTBEAT").toBe(before + 1);
  expect(screen.getByText(unavailable)).toBeInTheDocument();

  rename();
  await act(/** A later completed build can make the same setup readable. */ async () => emitChange([completion]));
  await waitFor(/** Wait for the rebuilt page to replace the refusal. */ () => expect(shownModelRow(RENAMED_MODEL)).toBeInTheDocument());
  expect(screen.queryByText(unavailable)).not.toBeInTheDocument();
  expect(reads.pages).toHaveLength(before + 2);
});

/** Run *change*, then let React Query's batched notification draw it. */
const drawn = (change: () => Promise<unknown>) => act(/** Flush the notification too. */ async () => {
  await change();
  await new Promise(/** Yield one task. */ (resolve) => setTimeout(resolve));
});

it("keeps refused Model rows hidden through an outage and a cache write", /** Only a REST answer may bring back rows the server refused. */ async () => {
  const { rename, original } = modelRowsResponses();
  const client = await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await waitFor(/** Wait for the page before refusing it. */ () => expect(shownModelRow("Early window")).toBeInTheDocument());
  const { queryKey } = client.getQueryCache().getAll().find(/** Select the Model rows read. */ (query) => query.queryKey.at(-1) === "analyze-rows")!;

  for (const status of [403, 503]) {
    rename(/** Refuse the page, then fail without an answer. */ () => { throw new CustomBenchmarkRequestError("No answer", status); });
    await drawn(/** Read the page again. */ () => client.refetchQueries({ queryKey }));
    expect(shownModelRow("Early window"), `ANALYZE_MODEL_ROWS_${status}`).toBeNull();
  }
  await drawn(/** Write rows no server answered. */ async () => { client.setQueryData(queryKey, original); });
  expect(shownModelRow("Early window"), "ANALYZE_MODEL_ROWS_CACHE_WRITE").toBeNull();

  rename();
  await act(/** Let the server answer. */ () => client.refetchQueries({ queryKey }));
  await waitFor(/** Wait for the allowed rows. */ () => expect(shownModelRow(RENAMED_MODEL)).toBeInTheDocument());
});

it("keeps the viewed Model row report open when another group is renamed", /** The report belongs to the row whose analysis was opened. */ async () => {
  const { rename } = modelRowsResponses();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  const reportHref = await openLateModelReport();

  rename();
  await act(/** Another tab saves a rename to the other row in the same setup. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the sibling's new name. */ () => expect(shownModelRow(RENAMED_MODEL)).toBeInTheDocument());
  expect(screen.queryByRole("heading", { name: "Late window" }), "ANALYZE_MODEL_ROWS_REPORT_RETAINED").not.toBeNull();
  expect(await screen.findByRole("link", { name: "Open complete SE Analyze report" })).toHaveAttribute("href", reportHref);
});

/** Serve a report whose files panel opens on results, with Summary available separately. */
function serveModelReportFiles() {
  const details = vi.mocked(fetchAnalysis);
  const files = vi.mocked(fetchAnalysisFile);
  const readDetail = details.getMockImplementation()!;
  const readFile = files.getMockImplementation()!;
  details.mockImplementation(/** Add a real-format results file to the saved report. */ async (...args) => {
    const detail = await readDetail(...args);
    return { ...detail, files: [...detail.files, { path: "results.csv", directory: false, sizeBytes: 0, digest: null, mode: null }] };
  });
  files.mockImplementation(/** Return each file in its stored format. */ async (id, path, signal) => {
    const entry = await readFile(id, path, signal);
    return path === "results.csv" ? { ...entry, content: "task_name,passed,error_type\ntask-a,True,\n" } : entry;
  });
  onTestFinished(/** Restore the shared Analyze fixtures. */ () => {
    details.mockImplementation(readDetail);
    files.mockImplementation(readFile);
  });
}

/** Open the report's Summary through the files panel instead of its default results file. */
async function openModelReportFile() {
  serveModelReportFiles();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  const href = await openLateModelReport();
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Report files/ }));
  const nav = await screen.findByRole("navigation", { name: "Analysis files" });
  expect(within(nav).getByRole("button", { name: "Results table" })).toHaveAttribute("aria-current", "page");
  await user.click(within(nav).getByRole("button", { name: "Summary" }));
  expect(within(nav).getByRole("button", { name: "Summary" })).toHaveAttribute("aria-current", "page");
  return href;
}

it.each(["settled", "building"] as const)("retains the selected report file through a %s sibling rename", /** Preserve the file and expansion when the same evidence returns. */ async (phase) => {
  const { original, rename } = modelRowsResponses();
  const href = await openModelReportFile();
  if (phase === "building") {
    rename(/** First read observes the definition mark. */ () => ({ ...original, items: [], total: 0, revision: "", building: true }));
    await act(/** Deliver the definition before its rebuild. */ async () => emitChange([RECIPIENT_DEFINITION]));
    expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Analysis files" })).not.toBeInTheDocument();
  }
  rename();
  await act(/** Deliver the final page for the rename. */ async () => emitChange([phase === "building" ? `leaderboard:${FIRST}` : RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the completed rename. */ () => expect(shownModelRow(RENAMED_MODEL)).toBeInTheDocument());
  expect(await screen.findByRole("link", { name: "Open complete SE Analyze report" })).toHaveAttribute("href", href);
  expect(screen.getByRole("button", { name: /Report files/ }).getAttribute("aria-expanded"), "ANALYZE_MODEL_REPORT_FILES_RETAINED").toBe("true");
  const nav = screen.getByRole("navigation", { name: "Analysis files" });
  expect(within(nav).getByRole("button", { name: "Summary" })).toHaveAttribute("aria-current", "page");
});

/** Serve the saved report row's setup without the editor's choices. */
function reportRowSummary(row: ReturnType<typeof modelPage>["items"][number]) {
  const { model_provider, model_name, reasoning_effort, harness, harness_version } = row.configuration;
  const model = { model_provider, model_name, reasoning_effort };
  const harness_versions = { [harness]: [harness_version] };
  const task_versions = [...new Set(row.evidence.map(/** Use the observed task versions. */ (item) => item.task_version))];
  const task_ids = [...new Set(row.evidence.map(/** Name each saved family once. */ (item) => item.task_id))];
  return {
    settings_id: SETUP, version: "v1", archived: false, editable: true, unavailable: false,
    task_count: task_ids.length, task_ids,
    groups: [{
      group_id: row.model_group_id, name: row.model_group_name, ...model, harness_versions,
      task_version_from: Math.min(...task_versions), task_version_to: Math.max(...task_versions),
    }],
  };
}

it("retains the selected report file when a Model setup reorders the same evidence", /** The same jobs and trials in another order still name the same report. */ async () => {
  const original = modelPage();
  const [early, late] = original.items;
  const first = late.evidence[0]!;
  const second = { ...early.evidence[0]!, configuration_id: first.configuration_id,
    task_id: "08888888-8888-4888-8888-888888888888", task_name: "code-review-team/ge-d03-llm-judge" };
  const evidence = [first, second];
  const jobIds = evidence.map(/** Capture the original jobs. */ (item) => item.job_id), trialIds = evidence.map(/** Capture the original trials. */ (item) => item.trial_id);
  let summary = reportRowSummary({ ...late, evidence });
  let page = { ...original, total: 1, items: [{ ...late, task_count: 2, covered_tasks: 2, completed_rounds: 1, evidence }] };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(/** Serve both versions of the saved task order. */ async (path) => {
    if (path.endsWith("/model-groups/default")) return { audience: "custom", settings_ids: { custom: SETUP } };
    if (path.includes("/model-groups/summary")) return summary;
    if (/\/leaderboard\/model-groups\?/.test(path)) return page;
    return groupsResponse(path);
  });
  const analyses = vi.mocked(fetchAnalyses);
  const read = analyses.getMockImplementation()!;
  analyses.mockImplementation(/** The persisted jobs report is unchanged when the request reorders jobs. */ async (target, ...args) => {
    const entries = await read({ kind: "run_group", groupId: first.group_id }, ...args);
    return target.kind === "jobs" ? entries.map(/** Serve the report's original evidence IDs. */ (entry) => ({
      ...entry, targetKind: "jobs", jobIds, trialIds,
    })) : entries;
  });
  onTestFinished(/** Restore the shared analysis reader. */ () => { analyses.mockImplementation(read); });
  const href = await openModelReportFile();

  summary = { ...summary, version: "v2", task_ids: summary.task_ids.slice().reverse() };
  page = { ...page, revision: "sha256:reordered-evidence", items: [{ ...page.items[0]!, evidence: evidence.slice().reverse() }] };
  await act(/** A settings save published the same task families in a different order. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the report read with the reordered jobs. */ () => expect(analyses).toHaveBeenCalledWith(expect.objectContaining({ kind: "jobs", jobIds: jobIds.slice().reverse() }), expect.anything()));
  expect(await screen.findByRole("link", { name: "Open complete SE Analyze report" })).toHaveAttribute("href", href);
  expect(screen.getByRole("button", { name: /Report files/ }).getAttribute("aria-expanded"), "ANALYZE_MODEL_REPORT_FILES_REORDERED_EVIDENCE").toBe("true");
  const nav = screen.getByRole("navigation", { name: "Analysis files" });
  expect(within(nav).getByRole("button", { name: "Summary" })).toHaveAttribute("aria-current", "page");
});

it("resets the report file panel when the viewed Model row's evidence changes", /** Same report id alone cannot retain files for a changed evidence scope. */ async () => {
  const { original, rename } = modelRowsResponses();
  await openModelReportFile();
  const [early, late] = original.items;
  rename(/** The viewed row now names a smaller trial set. */ () => ({
    ...original, revision: "sha256:different-evidence", items: [
      { ...early, model_group_name: RENAMED_MODEL },
      { ...late, evidence: late.evidence.slice(1) },
    ],
  }));
  await act(/** Deliver the changed evidence page for this setup. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the refreshed page to show the sibling's new name. */ () => expect(shownModelRow(RENAMED_MODEL)).toBeInTheDocument());
  await screen.findByRole("link", { name: "Open complete SE Analyze report" });
  expect(screen.getByRole("button", { name: /Report files/ })).toHaveAttribute("aria-expanded", "false");
});

it("dismisses an open Model report when its group is removed from the settled page", /** Saving the group again requires opening its report again. */ async () => {
  const { removeLate, rename } = modelRowsResponses();
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await openLateModelReport();

  removeLate();
  await act(/** Another editor deletes the viewed group. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the removed group to leave the page. */ () => expect(shownModelRow("Late window")).toBeNull());
  expect(shownModelRow("Early window")).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Late window" })).not.toBeInTheDocument();

  rename();
  await act(/** A later save restores the same group id. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the restored group's row. */ () => expect(shownModelRow("Late window")).not.toBeNull());
  expect(screen.queryByRole("heading", { name: "Late window" }), "ANALYZE_MODEL_ROWS_REMOVED_REPORT").toBeNull();
});

it("keeps a Model report closed when the only group is removed and restored", /** An empty saved setup ends the old report selection. */ async () => {
  const original = modelPage();
  const only = original.items[1]!;
  const setup = reportRowSummary(only);
  let summary = setup;
  let page = { ...original, items: [only], total: 1 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(/** Serve the current saved setup and its stored page. */ async (path) => {
    if (path.endsWith("/model-groups/default")) return { audience: "custom", settings_ids: { custom: SETUP } };
    if (path.includes("/model-groups/summary")) return summary;
    if (/\/leaderboard\/model-groups\?/.test(path)) return page;
    return groupsResponse(path);
  });
  await openLiveModelRows("custom", RECIPIENT_DEFINITION);
  await openLateModelReport();

  summary = { ...summary, version: "empty", groups: [] };
  await act(/** The last group was removed from the saved setup. */ async () => emitChange([RECIPIENT_DEFINITION]));
  expect(await screen.findByText(/No model groups are saved for this benchmark yet/)).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: "Late window" })).not.toBeInTheDocument();

  summary = { ...setup, version: "restored" };
  page = { ...page, revision: "sha256:restored-model" };
  await act(/** The settings API saved the group again with its previous id. */ async () => emitChange([RECIPIENT_DEFINITION]));
  await waitFor(/** Wait for the restored group before checking its report. */ () => expect(shownModelRow("Late window")).toBeInTheDocument());
  expect(screen.queryByRole("heading", { name: "Late window" }), "ANALYZE_MODEL_LAST_GROUP_RESTORED_REPORT").not.toBeInTheDocument();
  await openLateModelReport();
});

it.each([
  ["public", PUBLIC_DEFINITION, RECIPIENT_DEFINITION],
  ["custom", RECIPIENT_DEFINITION, PUBLIC_DEFINITION],
] as const)("follows the %s dataset definition for Metrics rows", /** The rows use the same audience subject as their summary. */ async (audience, subject, unrelated) => {
  const { reads, rename } = modelRowsResponses(audience);
  const client = await openLiveModelRows("dataset", subject);
  await waitFor(/** Wait for the first dataset Model page request. */ () => expect(reads.pages.length).toBeGreaterThan(0));
  await waitFor(/** Let the initial reads finish. */ () => expect(client.isFetching()).toBe(0));
  const before = reads.pages.length;
  rename();
  await act(/** Ignore the other audience's frame. */ async () => emitChange([unrelated]));
  expect(reads.pages).toHaveLength(before);
  await act(/** Deliver the dataset setup's definition. */ async () => emitChange([subject]));
  await waitFor(/** Wait for the matching audience's reread. */ () => expect(reads.pages).toHaveLength(before + 1));
  expect(reads.pages.at(-1)).toContain(`kind=${audience}`);
});

it("keeps the Standard group's rows on the SE Analyze tab under Standard", async () => {
  rememberScoped("custom", "standard", "custom");
  window.history.replaceState(null, "", "/?view=analyze&compare=");
  withSetup();
  const user = userEvent.setup();
  mount("custom");
  await user.click(await screen.findByRole("tab", { name: "SE Analyze" }));
  expect(await screen.findByRole("table", { name: "Model rows" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByText("Early window")).not.toBeInTheDocument();
});

it("says a Building group is building, not that it has no graded attempts", async () => {
  remember("custom", "standard");
  window.history.replaceState(null, "", "/?view=analyze");
  // The group was saved moments ago: its page answers Building until the build stores it.
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => path.endsWith("/model-groups/default") ? { audience: "custom", settings_ids: {} }
    : path.endsWith("/groups/summary") || !path.includes("/leaderboard?") ? groupsResponse(path)
    : { ...groupsResponse(path) as object, items: [], incomplete: [], total: 0, revision: "", building: true });
  mount("custom");
  expect(await screen.findByText(BUILDING_PAGE)).toBeInTheDocument();
  expect(screen.queryByText("No graded attempts in this group yet.")).not.toBeInTheDocument();
});

it("keeps a setup board's display choices through the hidden Standard group's refusal, and drops them for another setup", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  let rows = true, setup = SETUP;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.endsWith("/model-groups/default")) return { audience: "custom", settings_ids: { custom: setup } };
    if (path.includes("/model-groups/summary")) return settings({ settings_id: setup });
    if (/\/leaderboard\/model-groups\?/.test(path)) { if (!rows) throw new CustomBenchmarkRequestError("Service unavailable", 503); return modelPage(); }
    // The Standard groups behind the setup's board refuse this viewer throughout.
    if (path.endsWith("/leaderboard/groups/summary")) throw new CustomBenchmarkRequestError("Forbidden", 403);
    return groupsResponse(path);
  });
  const user = userEvent.setup();
  mount("custom");
  /** The first card's Table button on the setup's board. */
  const table = async () => (await screen.findAllByRole("button", { name: "Table" }))[0];
  await user.click(await table());
  expect(await table()).toHaveAttribute("aria-pressed", "true");
  // Model groups is on screen, so the refused Standard summary is never asked for.
  expect(vi.mocked(fetchCustomBenchmarkJson).mock.calls.some(([path]) => path.endsWith("/leaderboard/groups/summary"))).toBe(false);
  // The setup's rows fail, so the board leaves; Refresh brings it back.
  rows = false;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(screen.queryAllByRole("button", { name: "Table" })).toHaveLength(0));
  rows = true;
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  expect(await table()).toHaveAttribute("aria-pressed", "true");
  setup = "44444444-4444-4444-8444-444444444444";
  await user.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: setup }));
  await waitFor(async () => expect(await table()).toHaveAttribute("aria-pressed", "false"));
});

const UNAVAILABLE = "saved model-group tasks are unavailable; choose visible tasks";
/** A Standard group's page read, on a benchmark or a dataset. */
const standardPage = (path: string) => /\/leaderboard\?/.test(path) || /\/leaderboard\/groups\/[^/]+\/leaderboard/.test(path);

/** The first card's Table button on the setup's board. */
const table = async () => (await screen.findAllByRole("button", { name: "Table" }))[0];
/** Open *kind*'s saved setup on Metrics with live notices and press its first card's Table; `server` steers the next answers. */
async function setupBoardOnTable(kind: "custom" | "dataset", client = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } })) {
  // One server state answers every read: a saved task out of reach marks the summary unavailable and refuses the rows.
  const server = { hidden: false, rows: [] as number[], summaries: 0, rowReads: 0, standardReads: 0 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => {
    if (path.endsWith("/model-groups/default")) return { audience: "custom", settings_ids: { custom: SETUP } };
    if (path.includes("/model-groups/summary")) { server.summaries += 1; return settings({ unavailable: server.hidden }); }
    if (/\/leaderboard\/model-groups\?/.test(path)) {
      server.rowReads += 1;
      const status = server.rows.shift() ?? (server.hidden ? 409 : 0);
      if (status) throw new CustomBenchmarkRequestError(status === 409 ? UNAVAILABLE : "Service unavailable", status);
      return modelPage();
    }
    // The Standard group behind the setup's board refuses its page in the background throughout, with 404 as the API does.
    if (standardPage(path)) { server.standardReads += 1; throw new CustomBenchmarkRequestError("saved tasks or runs are unavailable; edit the group to choose evidence", 404); }
    return groupsResponse(path);
  });
  installFakeEventSource();
  onTestFinished(() => { vi.unstubAllGlobals(); });
  remember(kind, "models");
  window.history.replaceState(null, "", `/?view=analyze${kind === "dataset" ? "&leaderboard_models_audience=custom" : ""}`);
  mount(kind, client, undefined, true);
  await waitFor(() => expect(streamSubjects()).toContain(`leaderboard:${FIRST}`));
  await act(async () => markReady());
  await userEvent.setup().click(await table());
  expect(await table()).toHaveAttribute("aria-pressed", "true");
  await waitFor(() => expect(streamSubjects()).toContain(`leaderboard:${FIRST}`));
  await act(async () => markReady());
  return server;
}

/** Deliver the leaderboard notice that reads the setup's rows again and not its summary. */
const rowsNotice = () => act(async () => emitChange([`leaderboard:${FIRST}`]));
/** Whether every board status read named the one saved setup. */
const sameSetup = (kind: "custom" | "dataset") => statusSources().every((source) => JSON.stringify(source) === JSON.stringify({ kind, id: FIRST, settingsId: SETUP }));

it.each(["custom", "dataset"] as const)("opens a %s setup board's cards on their defaults once its rows settle on 409 for unavailable saved tasks", async (kind) => {
  const server = await setupBoardOnTable(kind);
  const summaries = server.summaries;
  server.hidden = true;
  await rowsNotice();
  expect(await screen.findByText(UNAVAILABLE)).toBeInTheDocument();
  expect(screen.queryAllByRole("button", { name: "Table" })).toHaveLength(0);
  server.hidden = false;
  await rowsNotice();
  const back = await table();
  expect(server.summaries, "MODEL_ROWS_409_SUMMARY_NOT_READ").toBe(summaries);
  expect(sameSetup(kind), "MODEL_ROWS_409_SAME_SETUP").toBe(true);
  expect(back, "MODEL_ROWS_409_RESETS_CHOICES").toHaveAttribute("aria-pressed", "false");
});

it.each(["custom", "dataset"] as const)("keeps a %s setup board's choices through a rows 503 without reading the Standard group", async (kind) => {
  const server = await setupBoardOnTable(kind);
  expect(server.standardReads).toBe(0);
  server.rows.push(503);
  await rowsNotice();
  expect(await screen.findByText("Service unavailable")).toBeInTheDocument();
  expect(screen.queryAllByRole("button", { name: "Table" })).toHaveLength(0);
  await rowsNotice();
  expect(await table(), "MODEL_ROWS_503_KEEPS_CHOICES").toHaveAttribute("aria-pressed", "true");
});

it.each(["custom", "dataset"] as const)("keeps a %s setup board's choices when a retry answers its rows after a 409", async (kind) => {
  const server = await setupBoardOnTable(kind, new QueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0, refetchOnWindowFocus: false } } }));
  const reads = server.rowReads;
  server.rows.push(409);
  await rowsNotice();
  await waitFor(() => expect(server.rowReads).toBe(reads + 2));
  expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument();
  expect(await table(), "MODEL_ROWS_RETRIED_409_KEEPS_CHOICES").toHaveAttribute("aria-pressed", "true");
});

const alternative = { model_provider: "xai", model_name: "grok", reasoning_effort: null };

/** Serve a model definition, the editor's observed choices and a first save under the same owner. */
function editableSetup(empty = false) {
  let definition = settings(empty ? { settings_id: null, task_ids: [], groups: [] } : {});
  const writes: unknown[] = [];
  withSetup();
  const read = vi.mocked(fetchCustomBenchmarkJson).getMockImplementation()!;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path, init) => {
    if (path.includes("/model-groups/summary")) return definition;
    if (!path.includes("/model-groups/settings")) return read(path, init);
    if (init?.method === "PUT") {
      const body = JSON.parse(String(init.body));
      writes.push(body);
      definition = settings({ ...body, version: "v2" });
    }
    return { ...definition, models: [model, alternative], harness_versions: { codex: ["1"] } };
  });
  return writes;
}

it("creates a first model group over Standard fallback results and loads its saved board", async () => {
  remember("custom", "models");
  const writes = editableSetup(true);
  mount("custom", undefined, undefined, false, true);
  await screen.findByLabelText("Leaderboard group");
  expect(screen.queryByRole("button", { name: "Create group" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Create model group" }));
  fireEvent.change(await screen.findByLabelText("Model and reasoning"), { target: { value: "1" } });
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await screen.findByText(/when this setup's scores last changed/);
  expect(writes).toEqual([{ version: "v1", task_ids: [FIRST], groups: [expect.objectContaining({ ...alternative, harness_versions: { codex: ["1"] } })] }]);
  expect(statusSources()).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP });
  expect(screen.queryByLabelText("Leaderboard group")).toBeNull();
});

it("edits a community model group in Analyze without a second model page or an eager choices read", async () => {
  const writes = editableSetup();
  mount("custom", undefined, undefined, false, true);
  await screen.findByText(/when this setup's scores last changed/);
  fireEvent.click(screen.getByRole("button", { name: /Manage model groups/ }));
  const paths = vi.mocked(fetchCustomBenchmarkJson).mock.calls.map(([path]) => path);
  expect(paths.filter((path) => path.includes("/model-groups?"))).toHaveLength(1);
  expect(paths.some((path) => path.includes("/model-groups/settings"))).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "Edit Reliable model" }));
  fireEvent.change(await screen.findByLabelText("Model and reasoning"), { target: { value: "1" } });
  const before = statusSources().length;
  fireEvent.click(screen.getByRole("button", { name: "Save model groups" }));
  await screen.findByText("xai / grok");
  expect(writes).toEqual([expect.objectContaining({ groups: [expect.objectContaining({ ...alternative, group_id: "33333333-3333-4333-8333-333333333333" })] })]);
  await waitFor(() => expect(statusSources().slice(before)).toContainEqual({ kind: "custom", id: FIRST, settingsId: SETUP }));
});

it("switches from read-only public dataset groups to personal model editing", async () => {
  window.history.replaceState(null, "", "/?view=analyze&leaderboard_models_audience=public");
  editableSetup();
  mount("dataset");
  await screen.findByText(/when this setup's scores last changed/);
  fireEvent.click(screen.getByRole("button", { name: /Manage model groups/ }));
  expect(screen.getByRole("button", { name: "Create model group" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "custom" } });
  await waitFor(() => expect(screen.getByLabelText("Model group audience")).toHaveValue("custom"));
  fireEvent.click(await screen.findByRole("button", { name: /Manage model groups/ }));
  fireEvent.click(screen.getByRole("button", { name: "Create model group" }));
  expect(await screen.findByLabelText("Model and reasoning")).toBeEnabled();
  expect(fetchCustomBenchmarkJson).toHaveBeenCalledWith(`/datasets/${FIRST}/leaderboard/model-groups/settings?kind=custom`, expect.anything());
  fireEvent.change(screen.getByLabelText("Model group audience"), { target: { value: "public" } });
  expect(screen.queryByLabelText("Model and reasoning")).toBeNull();
});

it("keeps model editing available without stored statistics and in custom SE Analyze", async () => {
  editableSetup();
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async (source) => {
    if ("settingsId" in source) throw new CustomBenchmarkRequestError("no statistics stored for this setup yet", 404);
    return BOARD_STATUS as never;
  });
  mount("custom", undefined, undefined, false, true);
  await screen.findByLabelText("Leaderboard group");
  expect(screen.queryByRole("button", { name: "Edit group" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Manage model groups/ }));
  fireEvent.click(screen.getByRole("button", { name: "Edit Reliable model" }));
  fireEvent.change(await screen.findByLabelText("Model name"), { target: { value: "manual" } });
  fireEvent.click(screen.getByRole("tab", { name: "SE Analyze" }));
  expect(screen.getByLabelText("Model name")).toHaveValue("manual");
  fireEvent.click(screen.getByRole("button", { name: "Standard" }));
  expect(screen.queryByLabelText("Model name")).toBeNull();
  expect(await screen.findByRole("button", { name: "Edit group" })).toBeEnabled();
});

it("keeps a custom reader's model controls read-only even when the summary allows editing", async () => {
  editableSetup();
  mount("custom");
  fireEvent.click(await screen.findByRole("button", { name: /Manage model groups/ }));
  expect(screen.getByRole("button", { name: "Edit Reliable model" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "Create model group" })).toBeDisabled();
});

/** Set up an owner with no saved model group, and answer the editor's settings read. */
function noModelGroups(audience: "custom" | "public" | null = null) {
  withSetup({ audience, settings: settings({ groups: [] }) });
  const answered = vi.mocked(fetchCustomBenchmarkJson).getMockImplementation()!;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path, init) => path.includes("/model-groups/settings") ? settings({ groups: [] }) : answered(path, init));
}

/** Every model setup read the page made, leaving out the opening view's. */
const modelReads = () => vi.mocked(fetchCustomBenchmarkJson).mock.calls.map(([path]) => String(path)).filter((path) => path.includes("/model-groups/") && !path.endsWith("/default"));

it("offers Create model group on Standard Analyze and opens a new one, reading no setup before the click", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  noModelGroups();
  const user = userEvent.setup();
  mount("custom", undefined, undefined, false, true);
  const model = await screen.findByRole("button", { name: "Create model group" });
  expect(screen.getByRole("button", { name: "Create group" }).nextElementSibling).toBe(model);
  expect(modelReads()).toEqual([]);
  await user.click(model);
  expect(await screen.findByRole("heading", { name: "Create model group" })).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Model groups" })).toHaveAttribute("aria-pressed", "true");
});

it.each([
  ["opens the asked draft on Analyze when tasks were added since the setup was last read", 0, 1, false],
  ["opens none on Analyze when a new read still finds no task", 0, 0, false],
  ["opens none on Analyze when the tasks are gone since the setup was last read", 1, 0, false],
  ["opens the asked draft on Analyze past a read begun before the click", 0, 1, true],
] as const)("%s", /** The held summary stays fresh for 30 s, as on the app's client. */ async (_, first, later, inFlight) => {
  window.history.replaceState(null, "", "/?view=analyze");
  noModelGroups();
  const answered = vi.mocked(fetchCustomBenchmarkJson).getMockImplementation()!;
  let tasks: number = first, holding = false, release = () => {};
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path, init) => {
    if (!path.includes("/model-groups/summary")) return answered(path, init);
    const answer = settings({ groups: [], task_count: tasks });
    if (!holding) return answer;
    holding = false;
    return new Promise((resolve) => { release = () => resolve(answer); });
  });
  let clock = Date.now();
  const now = vi.spyOn(Date, "now").mockImplementation(() => clock);
  onTestFinished(() => now.mockRestore());
  const user = userEvent.setup();
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
  mount("custom", client, undefined, false, true);
  await screen.findByRole("button", { name: "Create group" });
  await user.click(screen.getByRole("button", { name: "Model groups" }));
  await screen.findByRole("region", { name: "Manage model groups" });
  if (inFlight) {
    holding = true;
    act(() => { void client.invalidateQueries({ predicate: (query) => query.queryKey.includes("summary") }); });
  }
  await user.click(screen.getByRole("button", { name: "Standard" }));
  tasks = later;
  clock += 1000;
  await user.click(await screen.findByRole("button", { name: "Create model group" }));
  // A read held from before the click lands after it, with the count of its own time.
  await act(async () => release());
  await screen.findByRole("region", { name: "Manage model groups" });
  if (later) expect(await screen.findByRole("heading", { name: "Create model group" })).toBeInTheDocument();
  else {
    expect(await screen.findByText(/No visible task families are available/)).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Create model group" })).not.toBeInTheDocument();
  }
  // The click forgets only the model setup: Standard's group bar is drawn as before.
  await user.click(screen.getByRole("button", { name: "Standard" }));
  expect(screen.getByRole("button", { name: "Create group" })).toBeInTheDocument();
});

it.each([
  ["the viewer's own setup", null, PRESETS.contributor, true],
  ["the public setup to a non-admin", "public", PRESETS.contributor, false],
  ["the public setup to an admin", "public", PRESETS.admin, true],
] as const)("offers a dataset's model group under %s", async (_, audience, identity, offered) => {
  window.history.replaceState(null, "", "/?view=analyze");
  noModelGroups(audience);
  // Standard as a hand switch stores it under this opening setup.
  localStorage.setItem(`ge.leaderboard-grouping:${identity.userId}:dataset:${FIRST}`, JSON.stringify({ mode: "standard", opening: JSON.stringify([audience, null]) }));
  mount("dataset", undefined, identity);
  await screen.findByRole("button", { name: "Create group" });
  expect(screen.getByRole("button", { name: "Standard" })).toHaveAttribute("aria-pressed", "true");
  expect(screen.queryByRole("button", { name: "Create model group" }) !== null).toBe(offered);
});

it("opens no second draft when Analyze draws the model panel again", async () => {
  window.history.replaceState(null, "", "/?view=analyze");
  noModelGroups();
  const user = userEvent.setup();
  mount("dataset");
  await user.click(await screen.findByRole("button", { name: "Create model group" }));
  await screen.findByRole("heading", { name: "Create model group" });
  // Dataset SE Analyze takes the panel down and Metrics draws it again, with no Grouping switch between.
  await user.click(screen.getByRole("tab", { name: "SE Analyze" }));
  expect(screen.queryByRole("region", { name: "Manage model groups" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("tab", { name: "Metrics" }));
  await screen.findByRole("region", { name: "Manage model groups" });
  expect(screen.queryByRole("heading", { name: "Create model group" })).not.toBeInTheDocument();
});

const BUILT = "2026-12-23T19:53:18+00:00", REBUILT = "2026-12-23T19:56:24+00:00";
/** The line a board drawn from the build stored at *at* shows. */
const calculated = (at: string) => `Calculated ${new Date(at).toLocaleString()}`;
const boards = [["custom", "models"], ["dataset", "models"], ["dataset", "standard"]] as const;

/** The times stored rows carry when they and their board were stored together at *at*. */
const storedAt = (at: string) => ({ computed_at: at, board_computed_at: at });

/** Leave *kind*'s board open on REST with live notices; `server` steers what the next rows, status and board reads answer. */
async function leaveOpen(kind: "custom" | "dataset", grouping: "models" | "standard", status: Record<string, unknown> = {}, rows: Record<string, unknown> = {}, shared = false) {
  const server = { rows: { ...storedAt(BUILT), scores_updating: false, ...rows } as Record<string, unknown>, status: { computed_at: BUILT, ...status } as Record<string, unknown>, rowReads: 0 };
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(/** Serve one setup or group whose rows carry the server's build. */ async (path) => {
    if (path.endsWith("/model-groups/default")) return grouping === "models" ? { audience: "custom", settings_ids: { custom: SETUP } } : groupsResponse(path);
    if (path.includes("/model-groups/summary")) return settings();
    const setupRows = /\/leaderboard\/model-groups\?/.test(path);
    if (!setupRows && !standardPage(path)) return groupsResponse(path);
    server.rowReads += 1;
    return { ...(setupRows ? modelPage() : groupsResponse(path) as object), ...server.rows };
  });
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async () => ({ ...BOARD_STATUS, ...server.status }) as never);
  vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => ({ ...BOARD_READ, computed_at: server.status.computed_at }) as never);
  installFakeEventSource();
  onTestFinished(() => { vi.unstubAllGlobals(); });
  remember(kind, grouping);
  window.history.replaceState(null, "", "/?view=analyze");
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } } });
  const view = mount(kind, client, undefined, true, false, shared);
  // Each read waits for the stream to cover its subject, so ready is sent again as the page adds one.
  await waitFor(async () => { await act(async () => markReady()); expect(screen.getByText(calculated(BUILT))).toBeInTheDocument(); });
  await waitFor(() => expect(server.rowReads).toBeGreaterThan(0));
  return Object.assign(server, { client, view });
}

/** Deliver one rebuild notice and wait for the rows it reads again. */
async function rebuildNotice(server: { rowReads: number }) {
  const reads = server.rowReads;
  await rowsNotice();
  await waitFor(() => expect(server.rowReads).toBe(reads + 1));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
}

it.each(boards)("draws a %s %s board's new build on a page left open, and asks its status once", async (kind, grouping) => {
  const server = await leaveOpen(kind, grouping);
  const asked = statusSources().length;
  await rebuildNotice(server);
  expect(statusSources(), "ANOTHER_BOARDS_REBUILD").toHaveLength(asked);
  server.rows = { ...server.rows, ...storedAt(REBUILT) };
  server.status = { computed_at: REBUILT };
  await rebuildNotice(server);
  expect(await screen.findByText(calculated(REBUILT))).toBeInTheDocument();
  await rebuildNotice(server);
  expect(statusSources(), "ONE_STATUS_PER_REBUILD").toHaveLength(asked + 1);
});

it.each(boards)("clears a %s %s board's recalculating notice when its rebuild changed no figure", async (kind, grouping) => {
  const server = await leaveOpen(kind, grouping, { scores_updating: true }, { scores_updating: true });
  const asked = statusSources().length;
  expect(screen.getByText("Scores are being recalculated; this board refreshes when the new statistics are stored.")).toBeInTheDocument();
  server.rows = { ...server.rows, scores_updating: false };
  server.status = { computed_at: BUILT };
  await rebuildNotice(server);
  await waitFor(() => expect(screen.queryByText(/Scores are being recalculated/)).toBeNull());
  expect(statusSources()).toHaveLength(asked + 1);
});

/** The board's figures as the live copy delivers them, unchanged by the rows' new build. */
const DELIVERED = [{ part: '["board"]', digest: "g1", content: BOARD_READ.board }];
it.each([
  ["the shared answer", /** Serve the published answer's own row and parts. */ () => { synced.shared = { status: { ...BOARD_STATUS, computed_at: BUILT, run_in_progress: false, building: false, judging: null, invented_claims: null }, parts: DELIVERED, judgeParts: [] }; }, true],
  ["the live copy", /** Serve the board's parts, its rows still over REST. */ () => { synced.zero = pageReplica(() => undefined); synced.boards.set(BOARD_STATUS.board_id, DELIVERED); }, false],
] as const)("asks the status of a setup board %s draws at most once when its rows show a new build", async (drawnBy, deliver, shared) => {
  deliver();
  const server = await leaveOpen("custom", "models", { replicated: true }, {}, shared);
  const asked = statusSources().length;
  server.rows = { ...server.rows, ...storedAt(REBUILT) };
  await rebuildNotice(server);
  // The shared answer carries its status beside its parts; the live copy's parts do not say which build they are from.
  expect(statusSources()).toHaveLength(asked + (drawnBy === "the live copy" ? 1 : 0));
});

it.each(["custom", "dataset"] as const)("never draws the old figures again for a %s reader who lost the setup when its rebuild lands", async (kind) => {
  const server = await leaveOpen(kind, "models");
  let refuse!: () => void;
  /** Hold the next status reads until `refuse` answers the last one. */
  const held = () => vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(() => new Promise((_, reject) => { refuse = () => reject(new CustomBenchmarkRequestError("Trials unavailable", 404)); }));
  held();
  const [first, ...others] = modelPage().items;
  // A reader who lost a trial is scored live, so the rows carry no time of their own.
  server.rows = { computed_at: null, board_computed_at: BUILT, items: [{ ...first, evidence: first.evidence.slice(1) }, ...others] };
  const asked = statusSources().length;
  await rebuildNotice(server);
  expect(screen.queryByText(calculated(BUILT)), "OLD_ANSWER_KEPT_WHILE_ASKING").toBeNull();
  expect(screen.getByText("Loading stored statistics…")).toBeInTheDocument();
  expect(statusSources(), "ONE_STATUS_PER_LOSS").toHaveLength(asked + 1);
  await act(async () => refuse());
  expect(await screen.findByText(/Model group statistics are unavailable here \(Trials unavailable\)/)).toBeInTheDocument();
  held();
  await rowsNotice();
  expect(screen.queryByText(calculated(BUILT)), "OLD_ANSWER_AFTER_REFUSAL").toBeNull();
  server.view.unmount();
  mount(kind, server.client, undefined, true);
  await waitFor(async () => { await act(async () => markReady()); expect(statusSources().length).toBeGreaterThan(asked + 1); });
  expect(screen.queryByText(calculated(BUILT)), "OLD_ANSWER_ON_REOPEN").toBeNull();
});

const STANDARD_BUILT = "2026-12-23T18:00:00+00:00", REFUSED_NOTE = "Model group statistics are unavailable here (Trials unavailable); showing Standard groups.";
/** The status reads of the setup's board alone. */
const setupAsks = () => statusSources().filter((source) => "settingsId" in source).length;
/** Leave *kind*'s setup open, then refuse it as a removed trial does: `setup.answer` steers its next status reads. */
async function loseSetup(kind: "custom" | "dataset") {
  const server = await leaveOpen(kind, "models");
  const refused = async () => { throw new CustomBenchmarkRequestError("Trials unavailable", 404); };
  const setup: { answer: () => Promise<unknown> } = { answer: refused };
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async (source) => ("settingsId" in source ? setup.answer() : { ...BOARD_STATUS, computed_at: STANDARD_BUILT }) as never);
  vi.mocked(fetchAnalyzeBoard).mockImplementation(async (source) => ({ ...BOARD_READ, computed_at: "settingsId" in source ? server.status.computed_at : STANDARD_BUILT }) as never);
  const [first, ...others] = modelPage().items;
  server.rows = { computed_at: null, board_computed_at: BUILT, items: [{ ...first, evidence: first.evidence.slice(1) }, ...others] };
  await rowsNotice();
  expect(await screen.findByText(REFUSED_NOTE)).toBeInTheDocument();
  expect(screen.queryByText(calculated(BUILT)), "OLD_FIGURES_AFTER_REFUSAL").toBeNull();
  // Standard's own reads wait for the stream to cover their subjects.
  await drawn(async () => markReady());
  return Object.assign(server, { setup });
}

it.each(["custom", "dataset"] as const)("brings a %s reader back to the Model groups they chose once the board that refused them is rebuilt", async (kind) => {
  const server = await loseSetup(kind);
  const asked = setupAsks();
  let answer!: (status: object) => void;
  server.setup.answer = () => new Promise((resolve) => { answer = resolve; });
  await rowsNotice();
  await waitFor(() => expect(setupAsks(), "ASKED_AT_THE_STORED_BOARD").toBe(asked + 1));
  expect(screen.getByText(REFUSED_NOTE)).toBeInTheDocument();
  expect(screen.queryByText(calculated(BUILT)), "OLD_FIGURES_WHILE_ASKING").toBeNull();
  server.status = { computed_at: REBUILT };
  server.setup.answer = async () => ({ ...BOARD_STATUS, computed_at: REBUILT });
  await act(async () => answer({ ...BOARD_STATUS, computed_at: REBUILT }));
  await waitFor(async () => { await act(async () => markReady()); expect(screen.getByText(calculated(REBUILT))).toBeInTheDocument(); });
  expect(screen.queryByText(REFUSED_NOTE)).toBeNull();
  expect(screen.queryByText(calculated(BUILT)), "OLD_FIGURES_ON_RETURN").toBeNull();
});

it.each(["custom", "dataset"] as const)("keeps a %s reader whose setup stays refused on Standard, asking once per stored board", async (kind) => {
  await loseSetup(kind);
  for (let stored = 0; stored < 3; stored += 1) {
    const asked = setupAsks();
    await drawn(rowsNotice);
    expect(setupAsks(), "ONE_ASK_PER_STORED_BOARD").toBe(asked + 1);
    await drawn(async () => undefined);
    expect(setupAsks(), "NO_ASK_WITHOUT_ONE").toBe(asked + 1);
    expect(screen.getByText(REFUSED_NOTE)).toBeInTheDocument();
  }
});

it.each(["custom", "dataset"] as const)("leaves a %s reader who has picked Standard since on Standard, asking nothing for the setup", async (kind) => {
  const server = await loseSetup(kind);
  await userEvent.setup().click(screen.getByRole("button", { name: "Standard" }));
  await waitFor(() => expect(screen.queryByText(REFUSED_NOTE)).toBeNull());
  const asked = setupAsks();
  server.setup.answer = async () => ({ ...BOARD_STATUS, computed_at: REBUILT });
  server.status = { computed_at: REBUILT };
  await drawn(rowsNotice);
  expect(setupAsks()).toBe(asked);
  expect(screen.queryByText(calculated(REBUILT))).toBeNull();
});

it.each((["custom", "dataset"] as const).flatMap((kind) => [[kind, "nothing", 0], [kind, "a rebuild", 1], [kind, "a lost attempt", 1]] as const))(
  "asks a %s setup's board for its status as often as its first REST rows need after %s", async (kind, change, asks) => {
  window.history.replaceState(null, "", `/?view=analyze${kind === "dataset" ? "&leaderboard_models_audience=public" : ""}`);
  const { page, reads } = holdModelRows(kind);
  mount(kind);
  await expectBothLineup();
  expect(screen.getByText(/^Calculated /)).toBeInTheDocument();
  const asked = statusSources().length;
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  const [first, ...others] = page.items;
  const items = change === "a lost attempt" ? [{ ...first, evidence: first.evidence.slice(1) }, ...others] : page.items;
  // The stand-in's row was stored at 1000 ms, which REST writes to the microsecond.
  await act(async () => reads[0]!.resolve({ ...page, items, ...storedAt(change === "a rebuild" ? REBUILT : "1970-01-01T00:00:01.000400+00:00") }));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(statusSources(), "STATUS_AFTER_FIRST_ROWS").toHaveLength(asked + asks);
  expect(!!screen.queryByText(/^Calculated /), "OLD_BOARD_DRAWN").toBe(change !== "a lost attempt");
});

/** The parts of the build stored after `DELIVERED`. */
const NEXT_BUILD = [{ ...DELIVERED[0], digest: "g2" }];
/** Leave *kind*'s board open on the live copy's parts. */
async function leaveOpenLive(kind: "custom" | "dataset", grouping: "models" | "standard", status: Record<string, unknown> = {}) {
  synced.zero = pageReplica(/** Hold no stored rows page. */ () => undefined);
  synced.boards.set(BOARD_STATUS.board_id, DELIVERED);
  return leaveOpen(kind, grouping, { replicated: true, ...status });
}

it.each(boards)("draws a live %s %s board's build stored while the status asked after a lost attempt is still read", async (kind, grouping) => {
  const server = await leaveOpenLive(kind, grouping);
  const asked = statusSources().length;
  const answers: ((status: object) => void)[] = [];
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(/** Hold each status read. */ () => new Promise((resolve) => { answers.push(resolve as never); }));
  const [first, ...others] = (grouping === "models" ? modelPage() : groupPage).items as { evidence: unknown[] }[];
  server.rows = { computed_at: null, board_computed_at: BUILT, items: [{ ...first, evidence: first.evidence.slice(1) }, ...others] };
  await rebuildNotice(server);
  expect(screen.queryByText(calculated(BUILT)), "OLD_FIGURES_AFTER_LOSS").toBeNull();
  expect(statusSources(), "ONE_STATUS_PER_LOSS").toHaveLength(asked + 1);
  synced.boards.set(BOARD_STATUS.board_id, NEXT_BUILD);
  server.rows = { ...server.rows, board_computed_at: REBUILT };
  await rebuildNotice(server);
  await act(async () => answers[0]!({ ...BOARD_STATUS, replicated: true, computed_at: BUILT, scores_updating: true }));
  await waitFor(() => expect(answers, "BUILD_NOT_NOTICED").toHaveLength(2));
  await act(async () => answers[1]!({ ...BOARD_STATUS, replicated: true, computed_at: REBUILT }));
  expect(await screen.findByText(calculated(REBUILT))).toBeInTheDocument();
  expect(screen.queryByText(/Scores are being recalculated/)).toBeNull();
  await rebuildNotice(server);
  expect(statusSources(), "ONE_MORE_STATUS_PER_START_OVER").toHaveLength(asked + 2);
});

/** Deliver *kind*'s board parts, or take the live copy away with `undefined`, and let the page settle. */
const publish = (parts: unknown) => drawn(async () => synced.publishBoard(BOARD_STATUS.board_id, parts));
/** Where one rebuild falls among what the page hears: its rows' event, its board's parts and the live copy's own state. A custom
 *  Standard board's status key moves with each read of its rows, so it asks `custom` times. `figures` counts the reads of the figures. */
const ORDERS: Record<string, { live: boolean; custom: number; figures?: number; deliver: (rows: () => Promise<unknown>) => Promise<void> }> = {
  "with the live copy off": { live: false, custom: 1, deliver: async (rows) => { await rows(); } },
  "in its parts, then its rows": { live: true, custom: 2, figures: 0, deliver: async (rows) => { await publish(NEXT_BUILD); await rows(); } },
  "in its rows, then its parts": { live: true, custom: 1, figures: 1, deliver: async (rows) => { await rows(); await screen.findByText(calculated(REBUILT)); await publish(NEXT_BUILD); } },
  "in its rows alone, the live copy having stopped with its old parts": { live: true, custom: 1, figures: 1, deliver: async (rows) => { await rows(); } },
  "in its rows, then the live copy stops": { live: true, custom: 1, deliver: async (rows) => { await rows(); await publish(undefined); } },
  "as the live copy stops, then in its rows": { live: true, custom: 1, deliver: async (rows) => { await publish(undefined); await rows(); } },
  "in the first parts of a live copy that starts, then its rows": { live: false, custom: 2, deliver: async (rows) => { synced.zero = pageReplica(() => undefined); await publish(NEXT_BUILD); await rows(); } },
  "in its rows, then the first parts of a live copy that starts": { live: false, custom: 1, deliver: async (rows) => { await rows(); synced.zero = pageReplica(() => undefined); await publish(NEXT_BUILD); } },
};
it.each([...boards, ["custom", "standard"] as const].flatMap(([kind, grouping]) => Object.keys(ORDERS).map((order) => [kind, grouping, order] as const)))(
  "draws a %s %s board's build that shows %s, asking its status as often as it must", async (kind, grouping, order) => {
  const { live, custom, figures, deliver } = ORDERS[order];
  const [dBuilt, dRebuilt] = [wholePartsDigest(DELIVERED, null), wholePartsDigest(NEXT_BUILD, null)];
  const server = live ? await leaveOpenLive(kind, grouping, { parts_digest: dBuilt }) : await leaveOpen(kind, grouping, { replicated: true, parts_digest: dBuilt });
  const asked = statusSources().length;
  vi.mocked(fetchAnalyzeBoard).mockClear();
  server.rows = { ...server.rows, ...storedAt(REBUILT) };
  server.status = { ...server.status, computed_at: REBUILT, parts_digest: dRebuilt };
  await deliver(() => drawn(rowsNotice));
  expect(await screen.findByText(calculated(REBUILT))).toBeInTheDocument();
  const byRevision = kind === "custom" && grouping === "standard";
  expect(statusSources(), "STATUS_READS").toHaveLength(asked + (byRevision ? custom : 1));
  if (!byRevision || figures !== undefined) await rebuildNotice(server);
  if (!byRevision) expect(statusSources(), "ONE_STATUS_PER_REBUILD").toHaveLength(asked + 1);
  if (figures !== undefined) expect(fetchAnalyzeBoard, "FIGURES_READS").toHaveBeenCalledTimes(figures);
});

const LATER = "2026-12-23T19:58:00+00:00";
it.each(boards.flatMap(([kind, grouping]) => ([["stored with its board", BUILT, REBUILT], ["stored for this reader after it", LATER, LATER], ["scored live", null, null]] as const)
  .map(([rows, before, after]) => [kind, grouping, rows, before, after] as const)))(
  "asks a %s %s board that opens on rows %s for its status again only when they name a newer build", async (kind, grouping, _, before, after) => {
  const same = await leaveOpen(kind, grouping, {}, { computed_at: before, board_computed_at: BUILT });
  await drawn(async () => undefined);
  const once = statusSources().length;
  for (let read = 0; read < 3; read += 1) await rebuildNotice(same);
  expect(statusSources(), "NO_ASK_WITHOUT_A_REBUILD").toHaveLength(once);
  same.view.unmount();
  vi.mocked(fetchAnalyzeBoardStatus).mockClear();
  // The rebuild lands after the first status answer and before the first rows.
  await leaveOpen(kind, grouping, {}, { computed_at: after, board_computed_at: REBUILT });
  await drawn(async () => undefined);
  expect(statusSources(), "THE_FIRST_ROWS_NAME_A_NEWER_BUILD").toHaveLength(once + 1);
});

it.each(boards)("asks a %s %s board's status as before for rows that do not name its build", async (kind, grouping) => {
  const server = await leaveOpen(kind, grouping, {}, { computed_at: REBUILT, board_computed_at: undefined });
  await drawn(async () => undefined);
  const asked = statusSources().length;
  await rebuildNotice(server);
  expect(statusSources(), "THE_SAME_ROWS").toHaveLength(asked);
  server.rows = { ...server.rows, computed_at: LATER };
  await rebuildNotice(server);
  expect(statusSources(), "ANOTHER_BUILDS_ROWS").toHaveLength(asked + 1);
  // A setup's status is read by the page and by its board, and this client keeps no answer fresh between the two.
  expect(asked, "NO_ASK_AT_OPENING").toBe(grouping === "models" ? 2 : 1);
});

it("compares a dataset's Standard board with none of the parts its model setup's board showed", async () => {
  const user = userEvent.setup();
  await leaveOpenLive("dataset", "models");
  synced.boards.set(BOARD_STATUS.board_id, NEXT_BUILD);
  const asked = statusSources().length;
  await user.click(screen.getByRole("button", { name: "Standard" }));
  await waitFor(async () => { await act(async () => markReady()); expect(screen.getByText(calculated(BUILT))).toBeInTheDocument(); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve)); });
  expect(statusSources().slice(asked).filter((source) => !("settingsId" in source)), "STANDARD_STATUS").toHaveLength(1);
});

it.each(["custom", "dataset"] as const)("draws no board from before a lost attempt when a %s setup's Analyze opens again", async (kind) => {
  const server = await leaveOpen(kind, "models");
  vi.mocked(fetchAnalyzeBoardStatus).mockReturnValue(new Promise(() => undefined));
  const [first, ...others] = modelPage().items;
  server.rows = { ...server.rows, items: [{ ...first, evidence: first.evidence.slice(1) }, ...others] };
  await rebuildNotice(server);
  const asked = statusSources().length;
  server.view.unmount();
  mount(kind, server.client, undefined, true);
  await waitFor(async () => { await act(async () => markReady()); expect(statusSources().length).toBeGreaterThan(asked); });
  expect(screen.queryByText(calculated(BUILT)), "OLD_ANSWER_ON_REOPEN").toBeNull();
});
