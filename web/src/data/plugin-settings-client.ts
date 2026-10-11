/** Admin settings for the in-app plugins: who may launch each, and how its runs are made. */
import { z } from "zod";

import { API_BASE_URL } from "@/lib/api-base";

/** Everyone may launch, admins only, or nobody. */
export type PluginLaunch = "everyone" | "admins" | "off";

export interface PluginSettings {
  readonly plugin: string;
  readonly title: string;
  readonly version: string;
  readonly description: string;
  readonly launch: PluginLaunch;
  readonly agent: string | null;
  readonly model: string | null;
  /** One of the saving admin's own credentials; its runs are submitted as that admin. */
  readonly credentialId: string | null;
  readonly updatedAt: string | null;
}

export type PluginSettingsWrite = Pick<PluginSettings, "launch" | "agent" | "model" | "credentialId">;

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

/** Save one plugin's settings; an empty agent, model or credential is cleared. */
export async function savePluginSettings(plugin: string, write: PluginSettingsWrite): Promise<PluginSettings> {
  const response = await fetch(`${API_BASE_URL}/settings/plugins/${encodeURIComponent(plugin)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      launch: write.launch,
      agent: write.agent || null,
      model: write.model || null,
      credential_id: write.credentialId || null,
    }),
  });
  return fromWire(pluginWireSchema.parse(await parsed(response)));
}
