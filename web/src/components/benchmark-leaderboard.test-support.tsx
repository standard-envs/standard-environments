import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import type { ReactNode } from "react";
import { vi } from "vitest";
import type { DatasetLeaderboardPage, DatasetLeaderboardProgress, DatasetSummary } from "@/data/dataset-client";
import { IdentityProvider } from "@/lib/identity";
import { installFakeEventSource, LiveQueryProvider } from "@/lib/live-events.test-support";
import { ZeroReadProvider, zeroPackage } from "@/lib/zero-reads";
import { listenerOf, sync, syncJwt, zeroModule } from "@/lib/zero-reads.test-support";
import { BenchmarkLeaderboard } from "./benchmark-leaderboard";

/** Render one benchmark's leaderboard with an inspectable query client. */
export function renderLeaderboard() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  /** Gives the rendered leaderboard the test's query client. */
  const Wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { ...render(<BenchmarkLeaderboard datasetId={APEX_AGENTS.id} />, { wrapper: Wrapper }), client };
}

export const APEX_AGENTS: DatasetSummary = {
  id: "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11",
  org: "mercor",
  name: "apex-agents",
  version: "1.0.0",
  taskCount: 480,
  scoredRunCount: 3,
  licenseExpression: "CC-BY-4.0",
  sourceRevision: "abc1234",
  description: "Long-horizon tasks for autonomous workplace agents.",
  sourcePublishedAt: "2026-06-18T21:09:53Z",
  derived: false,
};

/** A settled page of completed rounds, empty unless *over* says otherwise. */
export function settledBoard(over: Partial<DatasetLeaderboardPage> = {}): DatasetLeaderboardPage {
  return {
    total: 0, limit: 500, offset: 0, taskCount: 480, items: [],
    incompleteRoundTotal: 0, incompleteRoundOffset: 0, nearestIncompleteRound: null, ...over,
  };
}

/** The progress of round 1 with 236 of 240 tasks covered and four still missing. */
export const completionProgress = (): DatasetLeaderboardProgress => ({
  configuration: {
    digest: `sha256:${"c".repeat(64)}`,
    modelProvider: "openai",
    modelName: "gpt-6.1-sol",
    modelQuantization: null,
    harness: "codex",
    harnessVersion: "0.159.2",
    reasoningEffort: "high",
    agentOptions: { reasoning_effort: "high" },
    credentialSource: "byo_oauth" as const,
    judges: [{
      backend: "claude-code",
      model: "claude-haiku-4-5-20251001",
      effort: "provider_default",
      modelQuantization: null,
      credentialSource: "byo_oauth" as const,
      credentialProvider: "anthropic",
      trialCount: 1,
    }],
  },
  contributors: [{ name: "Ada", taskCount: 236 }],
  roundNumber: 1,
  coveredTaskCount: 236,
  olderVersionTaskCount: 0,
  taskCount: 240,
  latestCompletedAt: "2026-10-01T10:00:00Z",
  missingTaskTotal: 4,
  missingTaskLimit: 20,
  missingTaskOffset: 0,
  missingTasks: [],
});

/** Round `roundNumber` with `covered` tasks done, keyed as the API sends every round. */
export const keyedProgress = (roundNumber: number, covered: number): DatasetLeaderboardProgress => {
  const progress = completionProgress();
  return {
    ...progress, roundNumber, coveredTaskCount: covered, missingTaskTotal: progress.taskCount - covered,
    roundKey: { config_digest: progress.configuration.digest, round_pool: "community", round_number: roundNumber },
  };
};

export const JUDGE = { backend: "openai", model: "gpt-5", effort: "high", model_quantization: null, trial_count: 4 };

/** Build a wire-shaped Zero completed row. */
export function zeroCompleted(modelName: string, roundNumber = 1) {
  return {
    rowId: `c-${modelName}-${roundNumber}`,
    roundId: null,
    completedRound: null,
    publicRow: {
      configuration: {
        digest: `sha256:${"a".repeat(64)}`, model_provider: "openai", model_name: modelName,
        model_quantization: null, model_parameters: null, model_load_settings: null,
        harness: "codex", harness_version: "0.100.0", reasoning_effort: "high", effective_reasoning_effort: "high",
        agent_options: {}, judges: [JUDGE],
      },
      contributor_shares: [{ user_id: "user-1", attributed: true, task_count: 4 }],
      round_number: roundNumber, score: 0.8, completed_at: "2026-12-01T01:30:00Z", task_count: 4,
      retained_metrics: null, cost_usd: 0.4, cost_covered_tasks: 4, runtime_seconds: 12, runtime_covered_tasks: 4,
      attempt_count: 4, imported_task_count: 0, older_version_task_count: 0,
    },
  };
}

/** Mount `BenchmarkLeaderboard` with real Zero and live providers enabled. */
export function renderWithZero() {
  installFakeEventSource();
  vi.stubEnv("NEXT_PUBLIC_GE_ZERO_URL", "https://sync.example.test");
  sync.userId = "dev-contributor";
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ token: syncJwt("viewer", "dev-contributor"), permissions_generation: 4 })));
  vi.spyOn(zeroPackage, "load").mockResolvedValue(zeroModule as unknown as Awaited<ReturnType<typeof zeroPackage.load>>);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return {
    client,
    ...render(
      <LiveQueryProvider client={client}>
        <IdentityProvider initialIdentity={{ userId: "dev-contributor", role: "contributor", displayName: "Dev", canReview: false, email: "dev@example.test" }}>
          <ZeroReadProvider>
            <BenchmarkLeaderboard datasetId={APEX_AGENTS.id} />
          </ZeroReadProvider>
        </IdentityProvider>
      </LiveQueryProvider>,
    ),
  };
}

/** Current Zero listener for `datasets.rounds` on `APEX_AGENTS`. */
export const boardListener = () => listenerOf({ rounds: { datasetId: APEX_AGENTS.id } });
