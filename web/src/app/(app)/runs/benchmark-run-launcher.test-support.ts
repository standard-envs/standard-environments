import type { Credential } from "@/contracts";
import type { CorpusTask } from "@/data/dataset-client";
import type { RunGroup } from "@/data/run-groups-client";

export const LAUNCHER_TEST_DATASET_ID = "6b1f4a2c-4a1e-4a9e-8f2b-2f0f0b6d9a11";

export const EMPTY_GROUP_DETAIL = {
  customBenchmarkId: null,
  trialDataVisible: true,
  totalTaskCount: 1,
  comparisonFingerprint: null,
  comparisonId: null,
  attempts: {
    completeCount: 0, scoredCount: 0, voidCount: 0, unscoredCount: 0, failedCount: 0,
    noAnswerCount: 0, refusalCount: 0, totalCount: 1,
  },
  elapsedSeconds: null,
  costUsd: null,
  harborAggregates: [],
  quotaPaced: null,
  stockout: null,
} as const;

/** A minimal submitted run group for launcher tests that must not submit. */
export function runGroup(overrides: Partial<RunGroup> = {}): RunGroup {
  return {
    ...EMPTY_GROUP_DETAIL,
    groupId: "63e9790c-66c5-489b-90de-09fe18ed07fa",
    datasetId: LAUNCHER_TEST_DATASET_ID,
    datasetManifestDigest: `sha256:${"a".repeat(64)}`,
    taskSetDigest: `sha256:${"b".repeat(64)}`,
    selectedTaskCount: 1,
    targetCount: 1,
    nAttempts: 1,
    plannedTrialCount: 1,
    submittedBy: "dev-contributor",
    createdAt: "2026-08-31T15:00:00Z",
    environment: "docker",
    targets: [{ harness: "aider", modelName: "openrouter/vendor/model", reasoningEffort: null, modelProvider: null, credentialSource: null, judge: null }],
    children: [],
    progress: {
      queuedCount: 1, runningCount: 0, placingCount: 0, acquiringCapacityCount: 0, bootingCount: 0,
      gradingCount: 0, agentPlacingCount: 0, agentAcquiringCapacityCount: 0, agentBootingCount: 0,
      agentRunningCount: 0, graderPlacingCount: 0, graderAcquiringCapacityCount: 0, graderBootingCount: 0,
      graderRunningCount: 0, terminalCount: 0, succeededCount: 0, failedCount: 0, cancelledCount: 0,
    },
    ...overrides,
  };
}

/** One public benchmark task returned by the task-list boundary. */
export function task(index: number): CorpusTask {
  return {
    id: `${String(index).padStart(8, "0")}-ccea-4887-b7f7-d8e53cd0d2f3`,
    org: "apex-agents",
    name: `apex-${index}`,
    title: `Task ${index}`,
    domain: "finance",
    category: null,
    difficulty: "hard",
    state: "accepted",
    version: 1,
    digest: `sha256:${String(index).repeat(64).slice(0, 64)}`,
    tags: [],
    appSlugs: [],
    createdAt: "2026-08-21T12:00:00Z",
    provenance: "benchmark_reference",
  };
}

/** A judge credential returned by the credential API mock. */
export function judgeCredential(id: string, label: string): Credential {
  return {
    id,
    provider: "openai",
    kind: "oauth_subscription",
    label,
    fingerprint: `sha256:${id}`,
    hint: "auth.json",
    credentialSource: "byo_oauth",
    health: "valid",
    usable: true,
    isDefault: false,
    createdAt: "2026-08-31T12:00:00Z",
    defaultMaxConcurrency: 2,
  };
}
