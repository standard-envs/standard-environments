import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";
import * as qa from "@/data/task-qa-client";
import { TaskQa } from "../task-qa";
import { rememberQaAnalyzeSelection } from "@/data/task-qa-analyze";
import type { TaskQaProps } from "./types";
import { evidenceGroups, evidencePreview } from "./evidence-test-support";

export const context = {
  task_ids: ["task"],
  group_ids: [],
  job_ids: [],
  analysis_ids: [],
  editable_paths: [],
};

vi.mock("@/data/custom-benchmark-leaderboard", async (importOriginal) => ({ ...await importOriginal<typeof import("@/data/custom-benchmark-leaderboard")>(), fetchLeaderboardGroupsSummary: vi.fn(async () => ({ groups: [{ group_id: "comparison" }] })), fetchBenchmarkLeaderboard: vi.fn(async () => ({ partition_id: "partition" })) }));

vi.mock("@/lib/identity", () => ({
  useIdentity: () => ({
    identity: { userId: "admin" },
    capabilities: { isAdmin: true },
  }),
}));
/** What the launch switch answers; it lets the caller in unless a test says otherwise. */
const access = vi.hoisted(() => ({ known: true, shown: true, needsPick: false, closed: false, failed: false }));
vi.mock("@/data/chat-access", () => ({ useChatAccess: () => access }));
export const chatAccess = access;
vi.mock("@/app/(app)/runs/benchmark-run-launcher", () => ({
  BenchmarkRunLauncher: () => null,
}));
vi.mock("@/app/(app)/tasks/selection-run", () => ({
  SelectionRun: () => null,
}));
vi.mock("@/data/plugin-settings-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/plugin-settings-client")>(),
  fetchPluginSettings: vi.fn().mockResolvedValue([]),
}));
vi.mock("@/data/task-qa-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/task-qa-client")>(),
  qaRequest: vi.fn(),
  qaStream: vi.fn(),
}));
vi.mock("@/data/dataset-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/dataset-client")>(),
  fetchCorpusTask: vi.fn(async (id: string) => ({ id })),
}));
vi.mock("@/data/analyses-client", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/data/analyses-client")>(),
  fetchAnalyses: vi.fn().mockResolvedValue([]),
}));

/** Make the prepared-refinement response match the full API contract used by the chat. */
export function preparedRevision(objective: string) {
  return { refinement_id: "prepared", objective, status: "prepared", target: {
    key: "prompts", benchmark_id: "benchmark", request: { prompt_workspace: true }, paths: ["review/SKILL.md"],
  }, candidate: {}, feedback: [], proposal_id: null, execution_status: null, error: null,
  discussion: { turn_ids: ["discussed"], omitted_turns: 0, omitted_bytes: 0 } };
}

/** Persist the exact rows used by benchmark-start scenarios. */
export async function analyzePreview(preference?: "standard" | "models") {
  const selection = { group_id: "comparison", partition_id: "partition", revision: "revision", candidate_ids: ["row:high", "row:medium"], analysis_ids: [] };
  await rememberQaAnalyzeSelection("admin", "benchmark", selection, ["trial-high", "trial-medium"], preference);
  const saved = JSON.parse(localStorage.getItem("ge.task-qa-analyze:admin:benchmark")!);
  return {
    ...context, group_ids: ["run"], selected_jobs: { run: ["job"] }, trial_ids: ["trial-high", "trial-medium"], analyze_selection: saved,
    analyze_snapshot: { group_name: "Shared comparison", rows: ["high", "medium"].map((effort) => ({ id: `row:${effort}`, configuration: { model_name: "gpt-6-luna", model_provider: "openai", reasoning_effort: effort, harness: "codex", harness_version: "1" }, run_ids: ["run"], trial_ids: [`trial-${effort}`] })) },
  } satisfies qa.QaContext;
}

/** Persist a Model groups handoff as the Analyze tab writes it: no leaderboard group, one saved model group. */
export async function modelsPreview() {
  // Analyze writes this handoff only while Model groups is the grouping.
  localStorage.setItem("ge.leaderboard-grouping:admin:custom:benchmark", "models");
  const selection = { grouping: "models" as const, group_id: null, partition_id: null, revision: "models-revision", candidate_ids: ["group:early"], analysis_ids: [] };
  await rememberQaAnalyzeSelection("admin", "benchmark", selection, ["trial-early"]);
  const saved = JSON.parse(localStorage.getItem("ge.task-qa-analyze:admin:benchmark")!);
  return {
    ...context, group_ids: ["run"], selected_jobs: { run: ["job"] }, trial_ids: ["trial-early"], analyze_selection: saved,
    analyze_snapshot: { group_name: "Model groups", rows: [{ id: "group:early", model_group: "Early window", configuration: { model_name: "gpt-6-luna", model_provider: "openai", reasoning_effort: "high", harness: "codex", harness_version: "1" }, run_ids: ["run"], trial_ids: ["trial-early"] }] },
  } satisfies qa.QaContext;
}

/** Create the default conversation row for a Task QA interaction test. */
export function emptyQaSession(): qa.QaSession {
  return {
    session_id: "session",
    title: "Question",
    context,
    context_revision: 1,
    status: "idle",
    model: "codex",
    error: null,
    turns: [
      {
        turn_id: "turn",
        message: "Why?",
        answer: "",
        status: "running",
        context_revision: 1,
        usage: {},
        evidence: [],
        feedback: null,
      },
    ],
    proposals: [],
    cursor: 3,
    artifacts: [],
  };
}

/** Register the shared Task QA mocks against the test module's mutable session fixture. */
export function setupTaskQaTest(
  getRow: () => qa.QaSession,
  setRow: (row: qa.QaSession) => void,
  setNotify?: (notify: Parameters<typeof qa.qaStream>[2]) => void,
) {
  beforeEach(() => {
    Object.defineProperty(HTMLElement.prototype, "scrollTo", {
      value: vi.fn(),
      configurable: true,
    });
    localStorage.clear();
    Object.assign(chatAccess, { known: true, shown: true, needsPick: false, closed: false, failed: false });
    window.history.replaceState(null, "", "/");
    localStorage.setItem("ge.task-qa:admin:my-tasks", "session");
    setRow(emptyQaSession());
    vi.mocked(qa.qaRequest).mockImplementation(async (path, method, body) => {
      const row = getRow();
      if (path.endsWith("/evidence-groups")) return evidenceGroups({ groups: [], executions: [] });
      if (path.endsWith("/evidence-selection")) return evidencePreview({ groups: [], executions: [] }, body);
      if (path === "/sessions") return { items: [row] };
      if (path.endsWith("/prompts")) return [];
      if (path.includes("/refinements?")) return [];
      if (path.includes("/task-runs")) return { items: [], next_offset: null };
      if (path.endsWith("/messages")) return { turn_id: "accepted", message: (body as { message: string }).message, answer: "", status: "queued", context_revision: row.context_revision, usage: {}, evidence: [], feedback: null };
      if (method === "PUT") {
        setRow({
          ...row,
          context: (body as { context: qa.QaContext }).context,
          context_revision: 2,
        });
        return getRow();
      }
      return row;
    });
    vi.mocked(qa.qaStream).mockImplementation(
      (_id, _cursor, onEvent, onConnection) => {
        setNotify?.(onEvent);
        onConnection(true);
        return vi.fn();
      },
    );
  });
  afterEach(() => vi.restoreAllMocks());
}

export let queryClient: QueryClient;

/** Render the Task QA drawer against a fresh query cache. */
export function mount(benchmarkId?: string, availableTasks = [{ id: "unrunnable", title: "Broken runtime task" }], props: Partial<TaskQaProps> = {}) {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <TaskQa
        benchmarkId={benchmarkId}
        availableTasks={availableTasks}
        {...props}
      />
    </QueryClientProvider>,
  );
}
