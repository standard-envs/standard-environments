/** Admin settings for the in-app plugins: who may launch each, and how its runs are made. */
import { z } from "zod";

import type { LaunchOptions, RunTargetSelection } from "@/contracts";
import type { RunLaunchRequest } from "@/data/run-setup";
import { API_BASE_URL } from "@/lib/api-base";

/** Everyone may launch, admins only, or nobody. */
export type PluginLaunch = "everyone" | "admins" | "off";

export interface PluginSettings extends PluginPick {
  readonly plugin: string;
  readonly title: string;
  readonly version: string;
  readonly description: string;
  readonly launch: PluginLaunch;
  readonly updatedAt: string | null;
}

/** The run form's resolved one-target request, saved for a plugin: `exact` sends
 *  `targets`, else `agents` and `models`, as `configuredRunRequest` chose. */
export interface PluginPick {
  readonly agent: string | null;
  readonly model: string | null;
  readonly exact: boolean;
  /** One of the saving admin's own credentials; its runs are submitted as that admin. */
  readonly credentialId: string | null;
  readonly gateway: "litellm" | null;
  readonly agentOptions: LaunchOptions;
  readonly harnessVersion: string | null;
  readonly compaction: boolean | null;
  /** The picker's own model id (`model` may be the catalog's Harbor name), so the page
   *  reopens on the pick. */
  readonly pickedModel: string | null;
}

export type PluginSettingsWrite = PluginPick & Pick<PluginSettings, "launch">;

/** The saved pick for the request the run form would send for *target*. */
export function pickFromRequest(request: RunLaunchRequest, target: RunTargetSelection): PluginPick {
  const exact = typeof request.selection !== "string";
  const agent = exact ? target.harness : (request.selection as string);
  return {
    agent,
    model: exact ? target.providerModelId ?? null : request.model ?? target.providerModelId ?? null,
    exact,
    credentialId: request.credentialId ?? null,
    gateway: request.gateway ?? null,
    agentOptions: request.agentOptions ?? {},
    harnessVersion: target.harnessVersion ?? null,
    compaction: request.compaction?.[agent] === false ? false : null,
    pickedModel: target.providerModelId ?? null,
  };
}

/** The picker selection a saved pick reopens on; none when nothing was picked. */
export function selectionOf(saved: PluginPick): RunTargetSelection | null {
  if (!saved.agent || !saved.pickedModel) return null;
  return {
    harness: saved.agent,
    providerModelId: saved.pickedModel,
    ...(saved.credentialId ? { credentialId: saved.credentialId } : {}),
    ...(saved.gateway ? { gateway: saved.gateway } : {}),
    ...(Object.keys(saved.agentOptions).length > 0 ? { options: saved.agentOptions } : {}),
    ...(saved.harnessVersion ? { harnessVersion: saved.harnessVersion } : {}),
    ...(saved.compaction === false ? { compaction: false } : {}),
  };
}

const pluginWireSchema = z.object({
  plugin: z.string(),
  title: z.string(),
  version: z.string(),
  description: z.string(),
  targets: z.array(z.string()),
  launch: z.enum(["everyone", "admins", "off"]),
  agent: z.string().nullable(),
  model: z.string().nullable(),
  exact: z.boolean(),
  credential_id: z.string().uuid().nullable(),
  gateway: z.literal("litellm").nullable(),
  agent_options: z.record(z.string(), z.union([z.string(), z.number(), z.boolean()])),
  harness_version: z.string().nullable(),
  compaction: z.boolean().nullable(),
  picked_model: z.string().nullable(),
  updated_at: z.string().nullable(),
});

/** One plugin's wire form, mapped to the client's names. */
function fromWire(wire: z.infer<typeof pluginWireSchema>): PluginSettings {
  return {
    plugin: wire.plugin,
    title: wire.title,
    version: wire.version,
    description: wire.description,
    launch: wire.launch,
    agent: wire.agent,
    model: wire.model,
    exact: wire.exact,
    credentialId: wire.credential_id,
    gateway: wire.gateway,
    agentOptions: wire.agent_options,
    harnessVersion: wire.harness_version,
    compaction: wire.compaction,
    pickedModel: wire.picked_model,
    updatedAt: wire.updated_at,
  };
}

/** The response's JSON, or an error carrying the API's message. */
async function parsed(response: Response): Promise<unknown> {
  const payload: unknown = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = (payload as { detail?: unknown } | null)?.detail;
    throw new Error(typeof detail === "string" ? detail : `Plugin settings request failed (${response.status}).`);
  }
  return payload;
}

/** Every shipped plugin with its settings; admins only. */
export async function fetchPluginSettings(signal?: AbortSignal): Promise<PluginSettings[]> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins`, { cache: "no-store", signal });
  return z.array(pluginWireSchema).parse(await parsed(response)).map(fromWire);
}

/** Save one plugin's settings: who may launch it and its saved pick. */
export async function savePluginSettings(plugin: string, write: PluginSettingsWrite): Promise<PluginSettings> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins/${encodeURIComponent(plugin)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      launch: write.launch,
      agent: write.agent || null,
      model: write.model || null,
      exact: write.exact,
      credential_id: write.credentialId || null,
      gateway: write.gateway,
      agent_options: write.agentOptions,
      harness_version: write.harnessVersion,
      compaction: write.compaction,
      picked_model: write.pickedModel,
    }),
  });
  return fromWire(pluginWireSchema.parse(await parsed(response)));
}
