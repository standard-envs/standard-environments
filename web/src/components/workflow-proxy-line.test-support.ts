import type { Credential } from "@/contracts";
import type { PluginSettings } from "@/data/plugin-settings-client";

export const AGY_ID = "c0000000-0000-4000-8000-000000000001";
export const WORKFLOW_PLUGIN_HREF = "/settings?section=plugins&plugin=workflow-refinement";

/** A `workflow-refinement` card with *credentialId* picked on the `agent` role. */
export function workflowPluginCard(
  credentialId: string | null,
  launch: PluginSettings["launch"] = "everyone",
  agent = "antigravity-cli",
  model = "gemini-3-pro",
): PluginSettings {
  const clis = ["claude-code", "codex", "antigravity-cli"];
  return {
    plugin: "workflow-refinement",
    title: "Workflow refinement",
    version: "0.1.0",
    description: "Refines workflow runs.",
    external: true,
    ownPicks: true,
    launch,
    clis,
    agent: null,
    model: null,
    credentialId: null,
    agentOptions: {},
    pickedModel: null,
    updatedAt: null,
    roles: [
      {
        role: "agent",
        clis,
        agent: credentialId ? agent : null,
        model: credentialId ? model : null,
        credentialId,
        agentOptions: {},
        pickedModel: credentialId ? model : null,
      },
    ],
  };
}

/** A vault credential fixture matching the API contract. */
export function workflowCredential(over: Partial<Credential> = {}): Credential {
  return {
    id: AGY_ID,
    provider: "antigravity",
    kind: "oauth_subscription",
    label: "my-agy-login",
    hint: "token",
    credentialSource: "byo_oauth",
    health: "valid",
    usable: true,
    isDefault: true,
    createdAt: "2026-12-25T00:00:00Z",
    ...over,
  };
}
