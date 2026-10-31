import { afterEach, expect, it, vi } from "vitest";
import { pageSchema, fetchBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { roundWire } from "./custom-benchmark-rounds.test-support";
import { leaderboardConfigurationWireSchema } from "./dataset-client";
import { GROUP_OWNERS } from "./leaderboard-group-owners";
import { fetchModelGroupPage, previewModelGroups, type ModelGroupWrite } from "./leaderboard-model-groups";
import { apiUrl } from "./test-support";

// Captured from the isolated API's preview before this model has any runs.
const placeholder = {
  "configuration_id": "sha256:50dba29d7e124fcdfc61d547372f3ec95094f868ac42f14e315f3167610d1ff8",
  "configuration": {
    "digest": "sha256:343dd0d1534949e8356084ad79e2a641a8aa506e5e2ae37da36e258525e45bb7",
    "model_provider": "openai",
    "model_name": "gpt-6.1-terra",
    "model_quantization": null,
    "model_parameters": null,
    "model_load_settings": null,
    "harness": "codex",
    "harness_version": "0.165.0",
    "reasoning_effort": "xhigh",
    "agent_options": {},
    "judges": []
  },
  "rank": null,
  "mean_score": null,
  "completed_rounds": 0,
  "task_count": 2,
  "covered_tasks": 0,
  "next_round_covered_tasks": 0,
  "pass_at_k": {},
  "evidence": [],
  "original_configurations": [],
  "usage": {
    "scored_attempts": 0,
    "rounds": 0,
    "per_round": null,
    "retained_metrics": null,
    "input_tokens": null,
    "input_covered_attempts": 0,
    "output_tokens": null,
    "output_covered_attempts": 0,
    "cached_input_tokens": null,
    "cached_input_covered_attempts": 0,
    "total_tokens": null,
    "total_tokens_covered_attempts": 0,
    "cost_usd": null,
    "cost_covered_attempts": 0,
    "cost_complete_attempts": 0,
    "cost_is_estimated": false,
    "average_agent_seconds": null,
    "agent_duration_covered_attempts": 0,
    "total_completion_seconds": null,
    "average_completion_seconds": null,
    "completion_duration_covered_attempts": 0
  },
  "model_group_id": "11111111-0000-4000-8000-0000000000bb",
  "model_group_name": "Terra before runs"
};
const pageFields = {
  "total": 1,
  "limit": 50,
  "offset": 0,
  "benchmark_id": "b23ec69e-eb2d-42ff-843c-c26b01eceb2c",
  "group_id": null,
  "partition_id": null,
  "partitions": [],
  "exclusions": {},
  "revision": "sha256:8bbc249497cf0cf0cfbb58b7b48fd2445b67e81976a4985bd8d31c6194f2fbe6",
  "revisions": [],
  "unresolved_group_ids": [],
  "ignore_task_versions": true,
  "source_unavailable": false,
  "scores_updating": false,
  "scores_stale": false,
  "computed_at": null
};
const settings: ModelGroupWrite = { version: "v1", task_ids: [], groups: [] };
const owners = [
  { owner: "custom", audience: "custom", path: "/custom-benchmarks/empty/leaderboard/model-groups" },
  { owner: "dataset", audience: "public", path: "/datasets/empty/leaderboard/model-groups" },
  { owner: "dataset", audience: "custom", path: "/datasets/empty/leaderboard/model-groups" },
] as const;

afterEach(/** Restore the real transport after each scenario. */ () => { vi.unstubAllGlobals(); });

/** Return the API's complete placeholder in both page collections. */
function emptyPage() {
  return { ...pageFields, items: [placeholder], incomplete: [placeholder] };
}

/** Remove one model-group identity field from a production row. */
function withoutModelGroupField(field: "model_group_id" | "model_group_name") {
  const row: Record<string, unknown> = { ...placeholder };
  delete row[field];
  return row;
}

/** Reject one malformed row in either collection through every owner transport. */
async function rejectsInvalidModelGroupRow(row: unknown) {
  for (const owner of owners) {
    for (const operation of ["page", "preview"] as const) {
      for (const collection of ["items", "incomplete"] as const) {
        serve({ ...emptyPage(), [collection]: [row] });
        const request = operation === "page"
          ? fetchModelGroupPage(owner.owner, "empty", owner.audience, 0, [])
          : previewModelGroups(owner.owner, "empty", owner.audience, settings);
        await expect(request).rejects.toThrow();
      }
    }
  }
}

/** Keep actual fetch serialization and response parsing in the exercised path. */
function serve(body: unknown) {
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(/** Return a fresh successful API response. */ async () => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

it.each(owners.flatMap(/** Exercise both production transports for each audience. */ (owner) => ["page", "preview"].map(/** Name the transport under test. */ (operation) => ({ ...owner, operation }))))("reads the zero-evidence $owner/$audience model group through $operation", /** Preserve an unranked future model without inventing a judge. */ async ({ owner, audience, path, operation }) => {
  const fetchMock = serve(emptyPage());
  const result = operation === "page"
    ? await fetchModelGroupPage(owner, "empty", audience, 0, [])
    : await previewModelGroups(owner, "empty", audience, settings);
  expect(result.items).toHaveLength(1);
  expect(result.incomplete).toEqual(result.items);
  expect(result.items[0]).toMatchObject({
    model_group_name: "Terra before runs", rank: null, mean_score: null, completed_rounds: 0,
    covered_tasks: 0, task_count: 2, evidence: [], original_configurations: [],
    configuration: { modelProvider: "openai", modelName: "gpt-6.1-terra", harness: "codex", harnessVersion: "0.165.0", reasoningEffort: "xhigh", judges: [] },
  });
  expect(result.items[0].configuration).not.toHaveProperty("judge");
  const kind = owner === "dataset" ? `&kind=${audience}` : "";
  expect(fetchMock.mock.calls[0]?.[0]).toBe(apiUrl(operation === "page" ? `${path}?limit=50&offset=0${kind}` : `${path}/preview${owner === "dataset" ? `?kind=${audience}` : ""}`));
  if (operation === "preview") expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: "POST", body: JSON.stringify(settings) });
});

it("preserves a populated model row's existing configuration transform", /** Compare every populated field with the shared Standard parser. */ async () => {
  const configuration = { ...roundWire().configuration, model_parameters: { temperature: 0.7 }, model_load_settings: { args: ["--local"] } };
  const row = { ...placeholder, configuration, rank: 1, mean_score: 0.5, completed_rounds: 1, covered_tasks: 2,
    original_configurations: [{ configuration_id: "original", configuration }],
    evidence: [{ task_id: "11111111-0000-4000-8000-000000000001", task_name: "Task A", trial_id: "11111111-0000-4000-8000-000000000002", job_id: "11111111-0000-4000-8000-000000000003", group_id: placeholder.model_group_id, round_number: 1, score: 0.5, included: true }] };
  const body = { ...pageFields, items: [row], incomplete: [] };
  serve(body);
  const result = await fetchModelGroupPage("custom", "empty", "custom", 0, []);
  const expected = pageSchema.parse(body);
  expect(result).toEqual({
    ...expected,
    items: [{ ...expected.items[0], model_group_id: placeholder.model_group_id, model_group_name: placeholder.model_group_name }],
  });
  expect(result.items[0].configuration).toMatchObject({ modelParameters: { temperature: 0.7 }, modelLoadSettings: { args: ["--local"] }, judges: [{ backend: "task_default", model: "task_default", effort: "provider_default", modelQuantization: null, trialCount: 3 }] });
});

it("rejects model rows missing their stable group id", /** Require identity in both collections across custom, public and personal transports. */ async () => {
  await rejectsInvalidModelGroupRow(withoutModelGroupField("model_group_id"));
});

it("rejects model rows missing their group name", /** Require identity in both collections across custom, public and personal transports. */ async () => {
  await rejectsInvalidModelGroupRow(withoutModelGroupField("model_group_name"));
});

it("rejects model rows with a malformed group id", /** Enforce the API's UUID identity contract on both collections and every owner transport. */ async () => {
  await rejectsInvalidModelGroupRow({ ...placeholder, model_group_id: "not-a-uuid" });
});

it("keeps Standard and community pages strict about missing judges", /** Reject the placeholder on both existing leaderboard transports. */ async () => {
  serve(emptyPage());
  expect(leaderboardConfigurationWireSchema.safeParse(placeholder.configuration).success).toBe(false);
  expect(pageSchema.safeParse(emptyPage()).success).toBe(false);
  await expect(fetchBenchmarkLeaderboard("empty", { revision: null, offset: 0 })).rejects.toThrow();
  await expect(GROUP_OWNERS.dataset.page("empty", { revision: null, offset: 0, groupId: "group" })).rejects.toThrow();

  const standardRow: Record<string, unknown> = { ...placeholder, configuration: roundWire().configuration };
  delete standardRow.model_group_id;
  delete standardRow.model_group_name;
  expect(pageSchema.safeParse({ ...emptyPage(), items: [standardRow], incomplete: [] }).success).toBe(true);
});
