import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, vi } from "vitest";
import * as identityStore from "@/lib/identity-store";
import { IdentityProvider } from "@/lib/identity";
import { LiveQueryProvider } from "@/lib/live-events.test-support";
import type { Identity } from "@/contracts";
import { fetchCustomBenchmarkJson } from "@/data/custom-benchmarks-client";
import { fetchAnalyzeBoard, fetchAnalyzeBoardStatus } from "@/data/analyze-board";
import groupPage from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groupsSummary from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";
import storedBoard from "@/components/analyze-board/fixtures/stored-board.json";
import type { useZeroDatasetRounds, useZeroRunGroupActivity } from "@/lib/zero-reads";
import { BenchmarkAnalyze } from "./benchmark-analyze";

const syncedState = vi.hoisted(() => ({ zero: undefined as unknown, runGroups: undefined as ReturnType<typeof useZeroRunGroupActivity>, invalidate: (client: { close: () => Promise<void> }) => { void client.close(); },
  evidence: undefined as {part: string}[] | undefined,
  /** Deliver a replacement evidence batch. */
  publishEvidence(parts: {part: string}[]) { this.evidence = parts; for (const listener of this.listeners) listener(); },
  // Each board's replicated parts by board id, read when the status says the board is replicated.
  boards: new Map<string, unknown>(),
  // A published selection's replicated grant, and whether each shared read was enabled.
  shared: undefined as unknown, sharedReads: [] as boolean[],
  // When set, the router answers with these params, as before its transition draws a newer address.
  heldSearch: undefined as string | undefined, datasetRounds: new Map<string, ReturnType<typeof useZeroDatasetRounds>>(), listeners: new Set<() => void>(),
  datasetRoundsEnabled: new Set<string>(), membersCalls: 0, personNamesIds: [] as string[][],
  /** Replace a board's replicated parts, as zero-cache would after a refresh. */
  publishBoard(id: string, parts: unknown) { this.boards.set(id, parts); for (const listener of this.listeners) listener(); },
  /** Replace a dataset's replicated stored rounds header, as zero-cache would on publish or withdrawal. */
  publishDatasetRounds(id: string, header: ReturnType<typeof useZeroDatasetRounds>) { this.datasetRounds.set(id, header); for (const listener of this.listeners) listener(); } }));
vi.mock("@/lib/zero-reads", async (importOriginal) => {
  const { useMemo, useSyncExternalStore } = await import("react");
  const { isZeroRevoked, useZeroListChange, useZeroReadRevokedAt } = await importOriginal<typeof import("@/lib/zero-reads")>();
  return { isZeroRevoked, useZeroListChange, useZeroReadRevokedAt, /** Disable replicated custom benchmark header in analyze board tests. */ useZeroCustomBenchmark: () => undefined, /** Answer a custom selection with the grant a case sets, else leave it to REST, as with no replica. */ useZeroAnalyzeGrant: (_source: unknown, enabled: boolean) => { syncedState.sharedReads.push(enabled); return { grant: enabled ? syncedState.shared : undefined, state: undefined }; }, useZeroPublicAnalyze: (_source: unknown, enabled: boolean) => { syncedState.sharedReads.push(enabled); return { grant: enabled ? syncedState.shared : undefined, state: undefined }; }, useZeroRunGroupActivity: () => syncedState.runGroups, useInvalidateZeroReadClient: () => syncedState.invalidate, useZeroReadClient: () => syncedState.zero, zeroReadQueries: { leaderboards: { page: (args: unknown) => args, datasetPage: (args: unknown) => args,
    evidenceParts: (args: unknown) => args,
    modelPage: /** Name the table a benchmark setup's page is read from. */ (args: object) => ({ ...args, table: "analyze_model_stats" }),
    datasetModelPage: /** Name the table a dataset setup's page is read from. */ (args: object) => ({ ...args, table: "analyze_dataset_model_stats" }) } },
    /** Deliver a complete parts result to the evidence reader, or leave the read to REST. */
    useZeroRows: function useZeroRows(id: string | undefined, open: (client: unknown, id: string) => {addListener: (fn: (rows: unknown[]) => void) => void}, _pick: unknown, enabled: boolean) {
      const evidence = useSyncExternalStore(listener => {
        syncedState.listeners.add(listener);
        return () => { syncedState.listeners.delete(listener); };
      }, () => syncedState.evidence);
      return useMemo(() => {
        if (!id || !enabled || !evidence) return undefined;
        let rows: unknown[] | undefined;
        const view = open({materialize: ({parts}: {parts: string[]}) => ({
          /** Limit the response to the requested names. */
          addListener: (fn: (rows: unknown[], result: string) => void) => fn(evidence.filter(row => parts.includes(row.part)), "complete"),
        })}, id);
        view.addListener(result => { rows = result; });
        return rows?.length ? rows : {zeroReadRevokedAt: Date.now()};
      }, [id, enabled, open, evidence]);
    },
    /** Serve controlled stored dataset rounds from `synced.datasetRounds`, defaulting to REST fallback. */
    useZeroDatasetRounds: (id: string | undefined, enabled = true) => {
      if (id && enabled) syncedState.datasetRoundsEnabled.add(id);
      return useSyncExternalStore((listener) => { syncedState.listeners.add(listener); return () => { syncedState.listeners.delete(listener); }; },
        () => (id && enabled ? syncedState.datasetRounds.get(id) : undefined));
    },
    /** Track any enabled missing-task member subscription; Analyze must never open one. */
    useZeroDatasetRoundMembers: (_id: string | undefined, _rowId: string | undefined, _ordinals: readonly number[], enabled = false) => {
      if (enabled) syncedState.membersCalls += 1;
      return undefined;
    },
    /** Track any non-empty contributor name lookup; Analyze snapshot mode requests none. */
    useZeroPersonNames: (ids: readonly string[]) => {
      if (ids.length) syncedState.personNamesIds.push([...ids]);
      return { rows: undefined, held: false };
    },
    useZeroBoardParts: (id: string | undefined) => useSyncExternalStore((listener) => { syncedState.listeners.add(listener); return () => { syncedState.listeners.delete(listener); }; },
      () => (id && syncedState.zero ? syncedState.boards.get(id) : undefined)),
    useZeroBoardView: (id: string | undefined) => useSyncExternalStore((listener) => { syncedState.listeners.add(listener); return () => { syncedState.listeners.delete(listener); }; },
      () => (id && syncedState.zero ? syncedState.boards.get(id) : undefined)),
    /** No test here serves a board split in two, so nothing asks for later parts. */
    useZeroLaterParts: () => undefined };
});
export const synced = syncedState;

export const FIRST = "11111111-1111-4111-8111-111111111111";
/** Model rows of the recorded Group 2 page: gpt-6-luna at xhigh and at low. */
export const XHIGH_ROW = "row:sha256:53109caf75f526c9ea3ae9d26f9cb9abf38a040f99a454907d5f7c29e396d337";
export const LOW_ROW = "row:sha256:ad55d4efe660b640bb26265318a837946d24e3a3eeb1eb11bf3602372bf5a608";
export const SECOND = "22222222-2222-4222-8222-222222222222";
export const OWNED_GROUPS_PATH = "/custom-benchmarks/11111111-1111-4111-8111-111111111111/analyze/owned-run-groups";
export const RECORDED_RUN_GROUPS = [
  "a6f63170-5bc1-4773-8131-f7fdfbb0e7d2",
  "2bb1c913-8002-4c1a-bafc-d2b12f5deedf",
  "46615ee6-4808-40a9-8ff0-38cb590ce8f1",
];

vi.mock("next/navigation", () => ({ useSearchParams: () => new URLSearchParams(syncedState.heldSearch ?? window.location.search), useRouter: () => ({ replace: (url: string) => window.history.replaceState(null, "", url) }) }));
vi.mock("@/components/analyze-control", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/components/analyze-control")>(),
  AnalyzeControl: ({ launchable, target, onView, onPick, onLaunched }: { launchable?: boolean; target: unknown; onView?: () => void; onPick?: (id: string) => void; onLaunched?: () => void }) => <><span data-launchable={String(launchable)} data-target={JSON.stringify(target)}>Analyze control</span>{onView ? <button onClick={onView}>View analysis</button> : null}{onPick ? <button onClick={() => onPick("55555555-5555-4555-8555-555555555555")}>Pick older</button> : null}{onLaunched ? <button onClick={() => onLaunched()}>Launched</button> : null}</> }));
export const CANCELLED = "44444444-4444-4444-8444-444444444444";
/** Slot counts as `RunGroupRead.progress` reports them; only the fields the Analyze tab reads. */
const progress = (succeeded: number, cancelled: number) => ({ queuedCount: 0, runningCount: 0, terminalCount: succeeded + cancelled, succeededCount: succeeded, failedCount: 0, cancelledCount: cancelled });
vi.mock("@/data/run-groups-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/run-groups-client")>(),
  fetchRunGroup: vi.fn(async (groupId: string) => ({ groupId, submittedBy: "dev-contributor" })),
  fetchRunGroups: vi.fn(async () => ({ total: 3, items: ([[FIRST, progress(6, 0)], [SECOND, progress(6, 0)], [CANCELLED, progress(0, 6)]] as const).map(([id, counts]) => ({
    groupId: id, submittedBy: "dev-contributor", createdAt: "2026-10-12T12:00:00Z", targets: [{ harness: "codex", harnessVersion: "1", modelName: "model", modelProvider: "openai", reasoningEffort: "high" }], environment: "docker", taskSetDigest: "sha256:abc", progress: counts,
    attempts: { completeCount: counts.succeededCount, scoredCount: counts.succeededCount, voidCount: 0, unscoredCount: 0, failedCount: 0, noAnswerCount: 0, refusalCount: 0, totalCount: counts.terminalCount }, children: [{ taskName: "code-review/ge-d02", taskVersion: id === SECOND ? 5 : 4, taskId: FIRST, jobId: `${id}-job`, currentJobId: `${id}-job`, status: "succeeded" }],
  })) })),
}));
vi.mock("@/data/run-observability", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/run-observability")>(),
  loadRunTraces: vi.fn(async (report) => report),
  fetchTrialSetObservability: vi.fn(async (id: string, trialIds: readonly string[]) => ({ schema: 1, extractor_version: 1, scope: "indexed", executions: trialIds.map((trial) => ({ execution_id: trial, trial_id: trial, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "gpt-6-luna", configuration: { harness_version: id }, outcome: "scored", reward: id === XHIGH_ROW ? .5 : 1, trace_status: "available", metrics: {}, tools: {}, findings: {}, criteria: [] })) })) }));
vi.mock("@/data/custom-benchmarks-client", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/custom-benchmarks-client")>(),
  // The recorded wire bodies, so the page schema parses what production sends.
  fetchCustomBenchmarkJson: vi.fn(async (path: string) => groupsResponse(path)) }));
/** A public dataset's group list as its route returns it: an admin's public group, then the viewer's own. */
export const PUBLIC_GROUP_MODELS = { codex: { "0.162.1": [["openai", "gpt-6.1-terra"]] } };
export const DATASET_GROUPS = { version: "groups-v1", archived: false, tasks: [], run_groups: [], task_versions: [1], harness_versions: { codex: ["0.162.1"] },
  harness_models: { codex: { "0.162.1": [["openai", "gpt-6.1-terra"], ["openrouter", "anthropic/claude-haiku-5.5"]] } },
  groups: groupsSummary.groups.map((g, i) => ({ ...g, kind: i === 0 ? "public" : "custom", version: `v${i}`, editable: i !== 0, ...(i === 0 ? { harness_models: PUBLIC_GROUP_MODELS } : {}) })) };
/** The recorded page as a dataset group serves it (shape read from APEX's on 2026-10-28): one partition, "",
    with no run groups, and each trial counted in the dataset's own pool. */
const datasetPage = (datasetId: string) => ({ ...groupPage, benchmark_id: datasetId, partition_id: "",
  partitions: groupPage.partitions.map((p) => ({ ...p, partition_id: "", run_group_ids: [] })),
  items: groupPage.items.map((item) => ({ ...item, evidence: item.evidence.map((e) => ({ ...e, group_id: datasetId })) })) });
/** The mocked API by path: a custom benchmark's group summary, a dataset's group list, or a group page. */
export function groupsResponse(path: string, datasetGroups: unknown = DATASET_GROUPS) {
  if (path === OWNED_GROUPS_PATH) return RECORDED_RUN_GROUPS;
  if (path.endsWith("/leaderboard/groups/summary")) return groupsSummary;
  // The opening-view answer for an owner with no saved model group, as `/model-groups/default` gives it.
  if (path.endsWith("/leaderboard/model-groups/default")) return { audience: null, settings_ids: {} };
  if (/^\/datasets\/[^/]+\/leaderboard\/groups$/.test(path)) return datasetGroups;
  const dataset = /^\/datasets\/([^/]+)\/leaderboard\/groups\/[^/]+\/leaderboard/.exec(path);
  return dataset ? datasetPage(decodeURIComponent(dataset[1])) : groupPage;
}
vi.mock("@/data/analysis-export", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/analysis-export")>();
  return { ...actual, buildExport: vi.fn(actual.buildExport) };
});
/** The board as the API stores it; a test that needs another document mocks the next read. */
/** The stored board of two configurations over three tasks, named as the recorded page's xhigh and low rows. */
export const BOARD_READ = { board_id: "11111111-1111-4111-8111-111111111111", judge_board_id: null, computed_at: "2026-10-23T14:00:00+00:00", scores_updating: false, scores_stale: false, judge: null,
  board: { ...storedBoard, configurations: storedBoard.configurations.map((c, i) => { const row = groupPage.items[i], cfg = row.configuration;
    // What Export reads, as `analyze_stats` stores it: the trials a run group counts, each with its run and job.
    const counted = row.evidence.filter((item) => item.included);
    return { ...c, id: row.configuration_id, model: cfg.model_name, provider: cfg.model_provider, harness: cfg.harness, harness_version: cfg.harness_version, effort: cfg.reasoning_effort,
      identity: `${cfg.model_name}|${cfg.harness}|${cfg.reasoning_effort}`,
      trial_ids: counted.map((item) => item.trial_id), trial_runs: Object.fromEntries(counted.map((item) => [item.trial_id, [item.group_id, item.job_id]])) }; }) } };
/** The status read beside `BOARD_READ`: its ids, flags and calculation time. */
export const BOARD_STATUS = { board_id: BOARD_READ.board_id, judge_board_id: null, computed_at: BOARD_READ.computed_at, scores_updating: false, scores_stale: false, regrades: storedBoard.stats.regrades, replicated: false };
vi.mock("@/data/analyze-board", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/analyze-board")>(),
  fetchAnalyzeBoard: vi.fn(async () => BOARD_READ), fetchAnalyzeBoardStatus: vi.fn(async () => BOARD_STATUS),
  fetchBoardNewTrials: vi.fn(async () => ({ trial_ids: [], launch_job_ids: [], launch_trial_ids: [] })) }));
// Charts draw on canvas, which jsdom lacks; what the page reads and selects is what these tests check.
vi.mock("@/components/analyze-board/echart", () => ({ EChart: ({ label }: { label: string }) => <div role="img" aria-label={label} /> }));
vi.mock("@/data/dataset-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/dataset-client")>(),
  fetchAllDatasetLeaderboard: vi.fn(async () => ({ items: [] })),
  fetchDatasetLeaderboard: vi.fn(async () => ({ items: [] })),
}));
// The issue panel has its own tests; stubbed at the query since it calls fetchIssues inside its module.
vi.mock("@/data/improvement-issues", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/data/improvement-issues")>();
  return { ...actual, issuesQuery: (...args: Parameters<typeof actual.issuesQuery>) => ({ ...actual.issuesQuery(...args), queryFn: async () => [] }) };
});
vi.mock("@/data/analyses-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/analyses-client")>(),
  fetchAnalyses: vi.fn(async (target) => [{ analysisId: target.groupId, status: "ready", agent: "codex", producer: "run-analysis@0.4.0", createdAt: "2026-10-12T12:00:00Z" }]),
  fetchBenchmarkAnalyses: vi.fn(async () => []),
  // A ready analysis always names its entry file (`AnalysisDetail.entryFile`).
  fetchAnalysis: vi.fn(async () => ({ entryFile: "SUMMARY.md", files: [{ path: "SUMMARY.md" }, { path: "metrics.json" }] })),
  fetchAnalysisLaunchOptions: vi.fn(async () => ({ refusal: null })),
  launchAnalysis: vi.fn(async (target) => ({ status: "queued", analysisId: target.groupId })),
  launchComparison: vi.fn(async () => ({ analysisId: "33333333-3333-4333-8333-333333333333", status: "queued" })),
  previewAnalysisDeletion: vi.fn(),
  deleteAnalysis: vi.fn(),
  // The API returns each file with its path (`taskFileFromWire`), whatever file is asked for.
  fetchAnalysisFile: vi.fn(async (id, path) => ({ path, content: JSON.stringify({
    schema: 1, extractor_version: 1, scope: "benchmark executions; excludes analyst usage",
    executions: [{ execution_id: id, trial_id: id, task_id: FIRST, task_name: "org/task", capability: "Coding", harness: "codex", model: "model", configuration: {}, outcome: "scored", reward: id === FIRST ? 0.5 : 1, trace_status: "available", metrics: {}, tools: {}, findings: { weaknesses: ["Missed edge case"] } }],
  }) })),
}));

beforeEach(() => {
  synced.zero = undefined;
  synced.evidence = undefined;
  synced.runGroups = undefined;
  synced.boards.clear();
  synced.shared = undefined;
  synced.sharedReads = [];
  synced.heldSearch = undefined;
  synced.datasetRounds.clear();
  synced.datasetRoundsEnabled.clear();
  synced.membersCalls = 0;
  synced.personNamesIds = [];
  identityStore.setIdentity(identityStore.PRESETS.contributor);
  // jsdom has no layout; viewing a SE Analyze report scrolls it into view.
  Object.defineProperty(Element.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  localStorage.clear();
  vi.clearAllMocks();
  // Clearing keeps an answer a case set, so each case starts on the stored board's own status and read again.
  vi.mocked(fetchAnalyzeBoardStatus).mockImplementation(async () => BOARD_STATUS as never);
  vi.mocked(fetchAnalyzeBoard).mockImplementation(async () => BOARD_READ as never);
  HTMLCanvasElement.prototype.getContext = () => null;
  vi.mocked(fetchCustomBenchmarkJson).mockImplementation(async (path) => groupsResponse(path));
  window.history.replaceState(null, "", `/?view=analyze&compare=${FIRST}&compare=${SECOND}&baseline=${FIRST}`);
});
afterEach(() => { cleanup(); vi.unstubAllEnvs(); });

/** Verify each cell has a named column header in its own table, including expanded rounds. */
export function expectColumnHeaders(value: HTMLElement, labels: string[]) {
  const row = value.closest("tr")!;
  const head = row.closest("table")!.tHead;
  expect(head).toHaveClass("sticky", "top-0", "bg-elev", "whitespace-nowrap");
  expect(head).toBeVisible();
  expect(row.cells).toHaveLength(labels.length);
  labels.forEach((label, index) => {
    const header = head!.rows[0].cells[index];
    expect(header).toHaveAttribute("scope", "col");
    expect(header).toHaveAccessibleName(label);
  });
}

/** Open SE Analyze, where a public benchmark picks its runs; its Metrics tab is the stored board. */
export async function openAnalyze() {
  await userEvent.setup().click(await screen.findByRole("tab", { name: "SE Analyze" }));
}

/** Click the button named *name* once it is enabled, after the reports it needs have loaded. */
export async function clickWhenEnabled(name: string) {
  const button = await screen.findByRole("button", { name });
  await waitFor(() => expect(button).toBeEnabled());
  await userEvent.setup().click(button);
}

/** Mount the comparison with isolated query state and, when requested, the live stream. */
export function mount(kind: "custom" | "dataset" = "dataset", client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } }), identity?: Identity, live = false, canEdit = false, shared = false) {
  const Provider = live ? LiveQueryProvider : QueryClientProvider;
  return render(<BenchmarkAnalyze source={{ kind, id: FIRST }} canEdit={canEdit} hasPrompts shared={shared} />, {
    wrapper: /** Supply the viewer and an isolated query client. */ ({ children }) => <IdentityProvider initialIdentity={identity}><Provider client={client}>{children}</Provider></IdentityProvider>,
  });
}
