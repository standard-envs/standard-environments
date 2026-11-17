import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { vi } from "vitest";
import { roundWire } from "@/data/custom-benchmark-rounds.test-support";
import { LeaderboardGrouping } from "./leaderboard-model-groups";

export const ID = "11111111-0000-4000-8000-0000000000aa";
export const GROUP = "11111111-0000-4000-8000-0000000000bb";
export const SECOND = "11111111-0000-4000-8000-0000000000cc";
export const SETUP = "22222222-0000-4000-8000-0000000000aa";
export const model = { model_provider: "openai", model_name: "gpt-test", reasoning_effort: "high" };
export const saved = { group_id: GROUP, name: "Reliable model", ...model, task_version_from: 2, task_version_to: 3, harness_versions: { codex: ["1"] } };

/** Match production settings, including exact reasoning and version choices. */
export function settings(overrides: Record<string, unknown> = {}) {
  return { settings_id: SETUP, version: "v1", groups: [saved], task_ids: [ID], archived: false, editable: true, unavailable: false, task_count: 2,
    tasks: [{ task_id: ID, task_name: "Task A", org: "ge", versions: [2, 3] }, { task_id: SECOND, task_name: "Task B", org: "ge", versions: [2, 3] }],
    task_versions: [2, 3], harness_versions: { codex: ["1", "2"] }, models: [model, { ...model, reasoning_effort: null }], ...overrides };
}

/** Preserve projected configuration identity and original trial evidence on each model-group row. */
export function row(overrides: Record<string, unknown> = {}) {
  return { configuration_id: "sha256:projected", model_group_id: GROUP, model_group_name: saved.name, configuration: roundWire().configuration,
    rank: 1, mean_score: 0.42, completed_rounds: 2, covered_tasks: 2, task_count: 2, next_round_covered_tasks: 1, pass_at_k: { "2": 0.6 },
    evidence: [{ task_id: ID, task_name: "Task A", trial_id: ID, job_id: ID, group_id: GROUP, round_number: 1, score: 0.42, included: true, task_version: 2 }], ...overrides };
}

/** Match the aggregate page, with incomplete groups included once in items. */
export function page(overrides: Record<string, unknown> = {}) {
  return { items: [row()], total: 1, limit: 50, offset: 0, revision: "sha256:tasks", revisions: [], incomplete: [], unresolved_group_ids: [], ...overrides };
}

const DEFAULT_OPENING = { audience: "custom", settings_ids: { custom: SETUP, public: SETUP } };

/** The opening-view answer, as the API's `/default` read returns it; a test assigns `answer`,
 *  and every file that does calls `resetOpening` in its `afterEach`. */
export const opening: { answer: object } = { answer: DEFAULT_OPENING };

/** Give the next test the default opening answer. */
export function resetOpening() { opening.answer = DEFAULT_OPENING; }

/** Mount either public or custom owners against observable production-shaped REST responses. */
export function mount(handler: (url: string, init?: RequestInit) => object | Promise<object> = /** Return the default model settings or aggregate page. */ (url) => url.includes("/settings") ? settings() : page(), ownerKind: "custom" | "dataset" = "custom", isAdmin = false, canEdit = true, retry: boolean | number = false) {
  const fetch = vi.fn(/** Preserve HTTP errors and delayed responses from the fixture handler. */ async (url: string, init?: RequestInit) => {
    // The summary is the settings answer without its choices, so one fixture feeds both reads.
    const result = String(url).endsWith("/default") ? opening.answer : await handler(String(url).replace("/summary", "/settings"), init);
    return result instanceof Response ? result : new Response(JSON.stringify(result));
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({ defaultOptions: { queries: { retry, retryDelay: 60_000 } } });
  render(<QueryClientProvider client={client}><LeaderboardGrouping benchmarkId={ID} devUserId="owner" ownerKind={ownerKind} isAdmin={isAdmin} canEdit={canEdit} standard={<p>Original Standard leaderboard</p>} /></QueryClientProvider>);
  return { fetch, client };
}

/** The browser storage key that remembers this viewer's grouping for one owner. */
export function groupingKey(ownerKind: "custom" | "dataset") { return `ge.leaderboard-grouping:owner:${ownerKind}:${ID}`; }

/** Remember Model groups as this viewer's choice for either owner kind, as its button does. */
export function modelUrl() { for (const kind of ["custom", "dataset"] as const) localStorage.setItem(groupingKey(kind), "models"); }
