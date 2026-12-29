import { afterEach, expect, it, vi } from "vitest";
import { pageSchema, fetchBenchmarkLeaderboard } from "./custom-benchmark-leaderboard";
import { roundWire } from "./custom-benchmark-rounds.test-support";
import { leaderboardConfigurationWireSchema } from "./dataset-client";
import { GROUP_OWNERS } from "./leaderboard-group-owners";
import { fetchEveryModelGroup, fetchModelGroupPage, fetchModelGroupSettings, modelGroupSettingsSchema, previewModelGroups, saveModelGroupSettings, type ModelGroupSettings, type ModelGroupWrite } from "./leaderboard-model-groups";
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
const freshSettings: ModelGroupSettings = {
  version: "sha256:0444a53e120f3d92d16fe2541af02cc0822a315e089d0ebc8097fcd9095c85c6",
  task_ids: [],
  groups: [],
  settings_id: null,
  archived: false,
  editable: true,
  unavailable: false,
  task_count: 2,
  tasks: [
    { task_id: "06d5bf3a-39f2-409f-8dd0-ff730e9fb7b1", task_name: "t-e45e97", org: "dev-contributor", versions: [1] },
    { task_id: "87864143-b8bb-468b-93e8-e0f9ee46c5df", task_name: "t-36c159", org: "dev-contributor", versions: [1] },
  ],
  task_versions: [1],
  harness_versions: {},
  models: [],
};
const savedGroup = {
  group_id: "0361e248-3288-4e75-ab65-a7940fa83066",
  name: "Terra before runs",
  model_provider: "openai",
  model_name: "gpt-6.1-terra",
  reasoning_effort: "xhigh",
  task_version_from: 1,
  task_version_to: 1,
  harness_versions: { codex: ["0.165.0"] },
};
const savedSettings: ModelGroupSettings = {
  ...freshSettings,
  settings_id: "dde12fbb-a452-4449-823c-5c8a6ca018a8",
  task_ids: [freshSettings.tasks[0]!.task_id],
  groups: [savedGroup],
};
const savedWrite: ModelGroupWrite = { version: savedSettings.version, task_ids: savedSettings.task_ids, groups: savedSettings.groups };
const settingsCases: { state: string; response: ModelGroupSettings; write: ModelGroupWrite }[] = [
  { state: "fresh", response: freshSettings, write: { version: freshSettings.version, task_ids: [], groups: [] } },
  { state: "saved", response: savedSettings, write: savedWrite },
];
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

/** Reject malformed settings identities through every audience's real fetch path. */
async function rejectsInvalidModelGroupSettings(body: unknown) {
  serve(body);
  for (const owner of owners) {
    await expect(fetchModelGroupSettings(owner.owner, "empty", owner.audience)).rejects.toThrow();
    await expect(saveModelGroupSettings(owner.owner, "empty", owner.audience, savedWrite)).rejects.toThrow();
  }
}

/** Keep actual fetch serialization and response parsing in the exercised path. */
function serve(body: unknown) {
  const fetchMock = vi.fn<(url: string, init?: RequestInit) => Promise<Response>>(/** Return a fresh successful API response. */ async () => new Response(JSON.stringify(body), { status: 200, headers: { "content-type": "application/json" } }));
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

// Next supports Safari 16.4 and Chrome 111, which have no URLSearchParams.size.
it.each([true, false])("keeps a dataset's audience on its settings read (URLSearchParams.size: %s)", /** Keeps a dataset's audience on the settings read whether or not URLSearchParams.size exists. */ async (sized) => {
  const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, "size")!;
  if (!sized) Reflect.deleteProperty(URLSearchParams.prototype, "size");
  try {
    const fetchMock = serve(settingsCases[0].response);
    await fetchModelGroupSettings("dataset", "empty", "public");
    expect(fetchMock.mock.calls[0]?.[0]).toBe(apiUrl("/datasets/empty/leaderboard/model-groups/settings?kind=public"));
  } finally {
    Object.defineProperty(URLSearchParams.prototype, "size", size);
  }
});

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

it.each(owners.flatMap(/** Exercise settings for every owner and audience. */ (owner) => settingsCases.flatMap(/** Cover fresh and saved API response shapes. */ (settingsCase) => ["GET", "PUT"].map(/** Name the real transport method. */ (method) => ({ ...owner, ...settingsCase, method })))))("transports $state settings over $method for $owner/$audience", /** Parse production-shaped responses and retain request serialization. */ async ({ owner, audience, path, state, response, write, method }) => {
  const fetchMock = serve(response);
  const result = method === "GET"
    ? await fetchModelGroupSettings(owner, "empty", audience)
    : await saveModelGroupSettings(owner, "empty", audience, write);
  expect(result).toEqual(response);
  expect(fetchMock.mock.calls[0]?.[0]).toBe(apiUrl(`${path}/settings${owner === "dataset" ? `?kind=${audience}` : ""}`));
  if (method === "PUT") expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: "PUT", body: JSON.stringify(write) });
  if (state === "saved") {
    expect(result.models).toEqual([]);
    expect(result.groups).toEqual([savedGroup]);
  }
});

it.each([
  ["group ID", { ...savedSettings, groups: [{ ...savedGroup, group_id: "not-a-uuid" }] }],
  ["settings ID", { ...savedSettings, settings_id: "not-a-uuid" }],
  ["selected task ID", { ...savedSettings, task_ids: ["not-a-uuid"] }],
  ["task choice ID", { ...savedSettings, tasks: [{ ...savedSettings.tasks[0]!, task_id: "not-a-uuid" }] }],
])("rejects malformed settings %s at response parsing", /** Match API UUID identity checks across all audiences. */ async (_field, body) => {
  await rejectsInvalidModelGroupSettings(body);
});

it("keeps a missing fresh settings id optional", /** Preserve the wire schema's optional id compatibility. */ async () => {
  const withoutSettingsId = { ...freshSettings };
  delete withoutSettingsId.settings_id;
  serve(withoutSettingsId);
  await expect(fetchModelGroupSettings("custom", "empty", "custom")).resolves.toEqual(withoutSettingsId);
  expect(modelGroupSettingsSchema.safeParse(withoutSettingsId).success).toBe(true);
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

/** Serve *total* saved groups, cut to 500 rows a page as the API cuts them; *stamp* replaces fields of each read. */
function serveGroups(total: number, stamp: (read: number) => object = () => ({})) {
  const rows = Array.from({ length: total }, (_, i) => ({ ...placeholder, model_group_id: `11111111-0000-4000-8000-${String(i).padStart(12, "0")}`, model_group_name: `Group ${i}` }));
  const offsets: number[] = [];
  vi.stubGlobal("fetch", vi.fn(/** Answer the asked page. */ async (url: string) => {
    const asked = new URL(url, "http://localhost").searchParams, offset = Number(asked.get("offset")), limit = Math.min(Number(asked.get("limit")), 500);
    offsets.push(offset);
    return Response.json({ ...pageFields, total, offset, limit, computed_at: "2026-12-23T18:00:00Z", items: rows.slice(offset, offset + limit), incomplete: [], ...stamp(offsets.length) });
  }));
  return { offsets, names: rows.map((row) => row.model_group_name), row: (index: number) => rows[index] };
}

it.each([[50, [0]], [500, [0]], [501, [0, 500]]])("reads all %i saved groups in as few pages as the API allows", async (total, reads) => {
  const { offsets, names } = serveGroups(total);
  const page = await fetchEveryModelGroup("custom", "many", "custom");
  expect(page.items.map((row) => row.model_group_name)).toEqual(names);
  expect(offsets).toEqual(reads);
  expect(page.limit).toBeGreaterThanOrEqual(total);
});

it("reads a live setup of two pages, which carry no calculation time", async () => {
  const { offsets, names } = serveGroups(501, () => ({ computed_at: null }));
  const page = await fetchEveryModelGroup("custom", "many", "custom");
  expect(page.items.map((row) => row.model_group_name)).toEqual(names);
  expect(offsets).toEqual([0, 500]);
});

it("refuses a live list where a score moved one group across the page edge", async () => {
  // The last group overtakes the first between the reads, so the second page repeats the group before it.
  const { offsets, row } = serveGroups(501, (read) => read === 1 ? { computed_at: null } : { computed_at: null, items: [row(499)] });
  await expect(fetchEveryModelGroup("custom", "many", "custom")).rejects.toThrow("The model groups changed while they were loading. Try again.");
  expect(offsets).toEqual([0, 500]);
});

it.each([
  ["revision", { revision: "sha256:rebuilt" }],
  ["calculation time", { computed_at: "2026-12-23T18:05:00Z" }],
  ["total", { total: 502 }],
  ["missing rows", { items: [] }],
])("never joins a second page that does not belong to the first, told by its %s", async (_field, rebuilt) => {
  const { offsets } = serveGroups(501, (read) => read === 1 ? {} : rebuilt);
  await expect(fetchEveryModelGroup("custom", "many", "custom")).rejects.toThrow("The model groups changed while they were loading. Try again.");
  expect(offsets).toEqual([0, 500]);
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

it("encodes same-seat filters and zero score bounds on both owners' Standard and Model pages", async () => {
  const filters = { seat_filters: [{ labels: { "team & rank": ["A+B"] } }], competitor_kind: "team" as const,
    step: "stage #1", min_score: 0, max_score: 0.5, include_unscored: true };
  const fetch = serve({ ...pageFields, items: [], incomplete: [], total: 0 });
  for (const owner of ["custom", "dataset"] as const) {
    await GROUP_OWNERS[owner].page("empty", { revision: null, groupId: "group", offset: 1, filters });
    await fetchModelGroupPage(owner, "empty", "custom", 1, [], undefined, 50, filters);
  }
  expect(fetch.mock.calls).toHaveLength(4);
  for (const [url] of fetch.mock.calls) {
    expect(Object.fromEntries(new URL(url, "http://localhost").searchParams)).toMatchObject({
      seat_filters: JSON.stringify(filters.seat_filters), competitor_kind: "team", step: "stage #1",
      min_score: "0", max_score: "0.5", include_unscored: "true", offset: "1",
    });
  }
});
