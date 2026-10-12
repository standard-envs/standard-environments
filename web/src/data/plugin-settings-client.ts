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
  /** The CLIs that can run a plugin; the picker offers only these. */
  readonly clis: readonly string[];
  readonly updatedAt: string | null;
}

/** The CLI, model id, credential and options a plugin's runs use. */
export interface PluginPick {
  readonly agent: string | null;
  readonly model: string | null;
  /** One of the saving admin's own sign-ins or API keys for the CLI's provider. */
  readonly credentialId: string | null;
  readonly agentOptions: LaunchOptions;
  /** The picker's own model id, so the page reopens on the pick. */
  readonly pickedModel: string | null;
}

export type PluginSettingsWrite = PluginPick & Pick<PluginSettings, "launch">;

/** Why a plugin cannot run on *request*'s route; null when it can. */
export function routeRefusal(request: RunLaunchRequest): string | null {
  if (request.gateway || typeof request.selection !== "string" || !request.credentialId) {
    return "Plugins run with your own sign-in or API key; gateway and OpenRouter routes are not offered.";
  }
  return null;
}

/** The saved pick for the request the run form would send for *target*. */
export function pickFromRequest(request: RunLaunchRequest, target: RunTargetSelection): PluginPick {
  return {
    agent: target.harness,
    model: request.model ?? target.providerModelId ?? null,
    credentialId: request.credentialId ?? null,
    agentOptions: request.agentOptions ?? {},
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
    ...(Object.keys(saved.agentOptions).length > 0 ? { options: saved.agentOptions } : {}),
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
  credential_id: z.string().uuid().nullable(),
  agent_options: z.record(z.string(), z.union([z.string(), z.number(), z.boolean()])),
  picked_model: z.string().nullable(),
  clis: z.array(z.string()),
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
    credentialId: wire.credential_id,
    agentOptions: wire.agent_options,
    pickedModel: wire.picked_model,
    clis: wire.clis,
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
      credential_id: write.credentialId || null,
      agent_options: write.agentOptions,
      picked_model: write.pickedModel,
    }),
  });
  return fromWire(pluginWireSchema.parse(await parsed(response)));
}
