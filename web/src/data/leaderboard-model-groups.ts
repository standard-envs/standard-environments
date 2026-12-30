import type { FacetFilters } from "@/lib/leaderboard-facets";
import { appendFacetFilters, startLeaderboardRead, workflowsSchema } from "./leaderboard-filters";
import { z } from "zod";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { pageSchema, rowSchema, storedEvidenceSchema } from "./custom-benchmark-leaderboard";
import { leaderboardConfigurationFromWire, leaderboardConfigurationWireSchema } from "./dataset-client";
import { GROUP_OWNERS, type GroupOwnerKind } from "./leaderboard-group-owners";

// Configured models may have no attempts yet; Standard rows still require a judge.
const modelGroupConfigurationSchema = leaderboardConfigurationWireSchema.extend({
  judges: z.array(leaderboardConfigurationWireSchema.shape.judges.element),
});
const modelGroupRowSchema = rowSchema.extend({
  model_group_id: z.string().uuid(), model_group_name: z.string(),
  configuration: modelGroupConfigurationSchema.transform(leaderboardConfigurationFromWire),
});
export type ModelGroupLeaderboardRow = z.infer<typeof modelGroupRowSchema>;
/** A Model groups page, as the REST read answers and the stored row keeps it. */
export const modelGroupPageSchema = pageSchema.extend({
  items: z.array(modelGroupRowSchema), incomplete: z.array(modelGroupRowSchema),
});
/** The replicated model page names its evidence separately. */
const storedModelGroupRowSchema = modelGroupRowSchema.omit({evidence: true}).and(storedEvidenceSchema);
export const storedModelGroupPageSchema = modelGroupPageSchema.extend({
  workflow_enriched: z.boolean().optional(), items: z.array(storedModelGroupRowSchema), incomplete: z.array(storedModelGroupRowSchema),
});
export type ModelGroupPage = z.infer<typeof modelGroupPageSchema>;

const identitySchema = z.object({ model_provider: z.string(), model_name: z.string(), reasoning_effort: z.string().nullable() });
// An observed identity as the editor offers it, with the level its runs ran at; a choice never reaches a write.
const modelChoiceSchema = identitySchema.extend({ effective_reasoning_effort: z.string().nullable().optional() });
export const modelGroupSchema = identitySchema.extend({
  group_id: z.string().uuid(), name: z.string(), task_version_from: z.number(), task_version_to: z.number(),
  harness_versions: z.record(z.string(), z.array(z.string())),
});
/** The saved setup as the panel shows it, read with no evidence behind it. */
export const modelGroupSummarySchema = z.object({
  workflows: workflowsSchema,
  settings_id: z.string().uuid().nullable().optional(),
  version: z.string(), task_ids: z.array(z.string().uuid()), groups: z.array(modelGroupSchema),
  archived: z.boolean(), editable: z.boolean(), unavailable: z.boolean(), task_count: z.number(),
});
export const modelGroupSettingsSchema = modelGroupSummarySchema.extend({
  tasks: z.array(z.object({ task_id: z.string().uuid(), task_name: z.string(), org: z.string(), versions: z.array(z.number()) })),
  task_versions: z.array(z.number()), harness_versions: z.record(z.string(), z.array(z.string())), models: z.array(modelChoiceSchema),
});
export type ModelGroup = z.infer<typeof modelGroupSchema>;
export type ModelGroupSummary = z.infer<typeof modelGroupSummarySchema>;
export type ModelGroupSettings = z.infer<typeof modelGroupSettingsSchema>;
export type ModelGroupWrite = Pick<ModelGroupSettings, "version" | "task_ids" | "groups">;
/** The audiences a model-group setup is saved under; the type and every parser read it. */
export const modelGroupAudienceSchema = z.enum(["custom", "public"]);
export type ModelGroupAudience = z.infer<typeof modelGroupAudienceSchema>;

/** Model-group reads live under their owner but never share Standard page or settings keys. */
export function modelGroupKey(ownerKind: GroupOwnerKind, userId: string, ownerId: string, audience: ModelGroupAudience) {
  return [...GROUP_OWNERS[ownerKind].key(userId, ownerId), "model-groups", audience];
}

/** What one refusal hides of a model setup: its saved groups, or its page at every order and offset. */
export const modelGroupScopes = {
  settings: (ownerKey: readonly unknown[]) => [...ownerKey, "settings"],
  summary: (ownerKey: readonly unknown[]) => [...ownerKey, "summary"],
  page: (ownerKey: readonly unknown[]) => [...ownerKey, "page"],
};

/** Name a copy no other group uses, compared as the API compares names, within its 200 characters. */
export function duplicateGroupName(name: string, groups: readonly { name: string }[]) {
  const taken = new Set(groups.map(/** Normalize each saved name. */ (group) => group.name.trim().toLowerCase()));
  for (let copy = 1; ; copy += 1) {
    const suffix = copy === 1 ? " copy" : ` copy ${copy}`;
    const candidate = `${name.slice(0, 200 - suffix.length).trimEnd()}${suffix}`;
    if (!taken.has(candidate.toLowerCase())) return candidate;
  }
}

/** Address a saved setup, page or preview in the selected dataset audience. */
function route(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, suffix = "", params = new URLSearchParams()) {
  if (ownerKind === "dataset") params.set("kind", audience);
  return `${GROUP_OWNERS[ownerKind].modelGroupsPath(ownerId)}${suffix}${params.toString() ? `?${params}` : ""}`;
}

/** Read exact saved rules and current choices without expanding the saved setup. */
export async function fetchModelGroupSettings(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, signal?: AbortSignal) {
  return modelGroupSettingsSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/settings"), { signal }));
}

/** Read the saved groups the panel lists, without the editor's choices or any evidence. */
export async function fetchModelGroupSummary(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, signal?: AbortSignal) {
  return modelGroupSummarySchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/summary"), { signal }));
}

const modelGroupDefaultSchema = z.object({
  audience: modelGroupAudienceSchema.nullable(),
  settings_ids: z.partialRecord(modelGroupAudienceSchema, z.string().uuid()),
});

/** Read which audience's saved model groups a leaderboard opens on, null opening Standard, and each audience's saved setup. */
export async function fetchModelGroupDefault(ownerKind: GroupOwnerKind, ownerId: string, signal?: AbortSignal) {
  return modelGroupDefaultSchema.parse(await fetchCustomBenchmarkJson(`${GROUP_OWNERS[ownerKind].modelGroupsPath(ownerId)}/default`, { signal }));
}

/** Replace this setup using its optimistic version token. */
export async function saveModelGroupSettings(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, settings: ModelGroupWrite) {
  return modelGroupSettingsSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/settings"), { method: "PUT", body: JSON.stringify(settings) }));
}

// These pages stay in memory with every benchmark read.
// The shared query client holds them, and the API admits one read per user and four per process.
/** Read every saved group with completed rounds, partial coverage and original evidence. */
export async function fetchModelGroupPage(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, offset: number, sort: readonly string[], signal?: AbortSignal, limit = 50, filters?: FacetFilters) {
  const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  appendFacetFilters(params, filters);
  if (sort.length) params.set("sort", sort.join(","));
  const withStart = startLeaderboardRead();
  return withStart(modelGroupPageSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "", params), { signal })));
}

/** Read every saved group for Analyze and Task QA in the API's largest pages. A list that misses or repeats a group, or joins pages of another
 *  `total`, revision or calculation time, throws, and the query's own retry reads again. Live pages carry no time: their scores may be moments apart. */
export async function fetchEveryModelGroup(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, signal?: AbortSignal): Promise<ModelGroupPage> {
  const page = await fetchModelGroupPage(ownerKind, ownerId, audience, 0, [], signal, 500);
  const items = [...page.items], changed = "The model groups changed while they were loading. Try again.";
  while (items.length < page.total) {
    const next = await fetchModelGroupPage(ownerKind, ownerId, audience, items.length, [], signal, 500);
    if (!next.items.length || next.total !== page.total || next.revision !== page.revision || next.computed_at !== page.computed_at) throw new Error(changed);
    items.push(...next.items);
  }
  // A score that moves a group across a page edge repeats one group and drops another.
  if (new Set(items.map((row) => row.model_group_id)).size !== page.total) throw new Error(changed);
  return { ...page, items, limit: Math.max(page.limit, items.length) };
}

/** Preview unsaved membership and rules without changing either saved leaderboard. */
export async function previewModelGroups(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, settings: ModelGroupWrite) {
  return modelGroupPageSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/preview"), { method: "POST", body: JSON.stringify(settings) }));
}
