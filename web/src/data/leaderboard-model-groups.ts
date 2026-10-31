import { z } from "zod";
import { fetchCustomBenchmarkJson } from "./custom-benchmarks-client";
import { pageSchema, rowSchema } from "./custom-benchmark-leaderboard";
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
const modelGroupPageSchema = pageSchema.extend({
  items: z.array(modelGroupRowSchema), incomplete: z.array(modelGroupRowSchema),
});

const identitySchema = z.object({ model_provider: z.string(), model_name: z.string(), reasoning_effort: z.string().nullable() });
export const modelGroupSchema = identitySchema.extend({
  group_id: z.string().uuid(), name: z.string(), task_version_from: z.number(), task_version_to: z.number(),
  harness_versions: z.record(z.string(), z.array(z.string())),
});
export const modelGroupSettingsSchema = z.object({
  settings_id: z.string().uuid().nullable().optional(),
  version: z.string(), task_ids: z.array(z.string().uuid()), groups: z.array(modelGroupSchema),
  archived: z.boolean(), editable: z.boolean(), unavailable: z.boolean(),
  tasks: z.array(z.object({ task_id: z.string().uuid(), task_name: z.string(), org: z.string(), versions: z.array(z.number()) })),
  task_versions: z.array(z.number()), harness_versions: z.record(z.string(), z.array(z.string())), models: z.array(identitySchema),
});
export type ModelGroup = z.infer<typeof modelGroupSchema>;
export type ModelGroupSettings = z.infer<typeof modelGroupSettingsSchema>;
export type ModelGroupWrite = Pick<ModelGroupSettings, "version" | "task_ids" | "groups">;
export type ModelGroupAudience = "custom" | "public";

/** Model-group reads live under their owner but never share Standard page or settings keys. */
export function modelGroupKey(ownerKind: GroupOwnerKind, userId: string, ownerId: string, audience: ModelGroupAudience) {
  return [...GROUP_OWNERS[ownerKind].key(userId, ownerId), "model-groups", audience];
}

/** Address a saved setup, page or preview in the selected dataset audience. */
function route(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, suffix = "", params = new URLSearchParams()) {
  if (ownerKind === "dataset") params.set("kind", audience);
  return `${GROUP_OWNERS[ownerKind].modelGroupsPath(ownerId)}${suffix}${params.size ? `?${params}` : ""}`;
}

/** Read exact saved rules and current choices without expanding the saved setup. */
export async function fetchModelGroupSettings(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, signal?: AbortSignal) {
  return modelGroupSettingsSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/settings"), { signal }));
}

/** Replace this setup using its optimistic version token. */
export async function saveModelGroupSettings(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, settings: ModelGroupWrite) {
  return modelGroupSettingsSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/settings"), { method: "PUT", body: JSON.stringify(settings) }));
}

/** Read every saved group with completed rounds, partial coverage and original evidence. */
export async function fetchModelGroupPage(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, offset: number, sort: readonly string[], signal?: AbortSignal) {
  const params = new URLSearchParams({ limit: "50", offset: String(offset) });
  if (sort.length) params.set("sort", sort.join(","));
  return modelGroupPageSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "", params), { signal }));
}

/** Preview unsaved membership and rules without changing either saved leaderboard. */
export async function previewModelGroups(ownerKind: GroupOwnerKind, ownerId: string, audience: ModelGroupAudience, settings: ModelGroupWrite) {
  return modelGroupPageSchema.parse(await fetchCustomBenchmarkJson(route(ownerKind, ownerId, audience, "/preview"), { method: "POST", body: JSON.stringify(settings) }));
}
