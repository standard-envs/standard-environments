import { comparisonRequestKey, type ComparisonArgs } from "../../../services/zero/src/comparison";
import page from "@/data/__fixtures__/code-review-leaderboard-group-page.json";
import groups from "@/data/__fixtures__/code-review-leaderboard-groups-summary.json";

export const COMPARISON_BENCHMARK = "11111111-1111-4111-8111-111111111111";
export const COMPARISON_CANDIDATE = `row:${page.items[0].configuration_id}`;
const TASK = "22222222-2222-4222-8222-222222222222";
const TRIAL = "44444444-4444-4444-8444-444444444444";

/** Use original API DTOs and a minimal exact observability snapshot, including a recorded zero. */
export function comparisonDocument(tokens = 120, total = page.total) {
  return {
    version: 1 as const, source_version: 1,
    benchmark: { benchmark_id: COMPARISON_BENCHMARK, owner_id: "alice", can_edit: true, can_share: true,
      name: "Synced private benchmark", description: "", visibility: "private", domain_keys: [], capability_keys: [], environment_keys: [],
      taxonomy_version: "v1", tags: [], task_count: 1, archived_at: null, created_at: "2026-10-12T12:00:00Z", updated_at: "2026-10-12T12:00:00Z" },
    groups, page: { ...page, total },
    metrics: { [COMPARISON_CANDIDATE]: { group: null, lineage: [], jobs: {},
      trials: { [TRIAL]: { trial_id: TRIAL, task_id: TASK, agent_name: "codex", agent_version: "1", model_name: "gpt-6-luna", model_provider: "openai", reasoning_effort: "xhigh",
        exception_type: null, started_at: null, finished_at: null, cost_usd: null, n_input_tokens: tokens, n_output_tokens: 0, n_cache_tokens: null,
        reward: 1, reward_dimension: "reward", rewards: [{ dimension: "reward", value: 1, status: "scored", error: null }], criterion_results: [], harbor_payload: {} } },
      tasks: { [TASK]: { org: "private", name: "synced-task" } }, projections: {} } },
  };
}

/** Build an authorized row for exactly one subscribed key. */
export function comparisonRow(args: ComparisonArgs, tokens = 120, total?: number, generation = 1, userId = "alice") {
  return { snapshotId: "snapshot", userId, benchmarkId: args.benchmarkId, requestKey: comparisonRequestKey(args), sourceVersion: generation, generation,
    publishedGeneration: generation, authorizationEpoch: 1, state: "ready", updatedAt: generation * 1000,
    document: { ...comparisonDocument(tokens, total), source_version: generation, benchmark: { ...comparisonDocument(tokens, total).benchmark, benchmark_id: args.benchmarkId }, page: { ...comparisonDocument(tokens, total).page, offset: args.offset ?? 0 } } };
}

/** Drive the production hook's subscription and connection lifecycle without a network service. */
export function comparisonReplica(initial: (args: ComparisonArgs) => unknown = comparisonRow) {
  const listeners = new Map<(row: unknown) => void, ComparisonArgs>();
  const connections = new Set<(state: { name: string }) => void>();
  const requests: ComparisonArgs[] = [];
  let state = { name: "connected" };
  let rows = initial;
  return {
    requests,
    connection: { state: { get current() { return state; }, subscribe(listener: (state: { name: string }) => void) { connections.add(listener); return () => { connections.delete(listener); }; } } },
    /** Register a viewport and deliver its currently replicated row. */
    materialize(args: ComparisonArgs) {
      requests.push(args);
      return { addListener(listener: (row: unknown) => void) { listeners.set(listener, args); listener(rows(args)); return () => { listeners.delete(listener); }; }, destroy() {} };
    },
    /** Atomically replace all active viewport results. */
    publish(next: (args: ComparisonArgs) => unknown) { rows = next; for (const [listener, args] of listeners) listener(rows(args)); },
    /** Close the shared replica when fresh authorization refuses its identity. */
    close() { state = { name: "closed" }; for (const listener of connections) listener(state); return Promise.resolve(); },
    /** Report connection loss independently of data removal. */
    disconnect() { state = { name: "disconnected" }; for (const listener of connections) listener(state); },
  };
}
