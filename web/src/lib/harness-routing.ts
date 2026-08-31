import type { AgentRosterEntry } from "@/contracts";

export function agentOffersModel(
  agent: AgentRosterEntry,
  providerModelId: string,
): boolean {
  if (agent.state !== "available") return false;
  const models = agent.modelCatalog.models;
  if (models) {
    return (
      agent.modelCatalog.freshness === "fresh" &&
      models.some(
        (model) => model.providerModelId === providerModelId && model.available,
      )
    );
  }
  return agent.modelCatalog.choices.includes(providerModelId);
}

export function discoverableModels(
  agents: readonly AgentRosterEntry[],
): readonly string[] {
  return modelDiscoveryOptions(agents)
    .filter((model) => model.available)
    .map((model) => model.id);
}

export function modelDiscoveryOptions(
  agents: readonly AgentRosterEntry[],
): readonly { id: string; available: boolean; reason?: string }[] {
  const options = new Map<
    string,
    { id: string; available: boolean; reason?: string }
  >();
  const retain = (id: string, available: boolean, reason?: string) => {
    const current = options.get(id);
    if (!current || (!current.available && available)) {
      options.set(id, { id, available, ...(reason ? { reason } : {}) });
    }
  };
  for (const agent of agents) {
    if (agent.modelCatalog.models) {
      for (const model of agent.modelCatalog.models) {
        const available =
          agent.state === "available" &&
          agent.modelCatalog.freshness === "fresh" &&
          model.available;
        retain(
          model.providerModelId,
          available,
          model.availabilityReason ?? agent.modelCatalog.reason ?? agent.reason,
        );
      }
    } else if (agent.state === "available") {
      for (const model of agent.modelCatalog.choices) retain(model, true);
    }
  }
  return [...options.values()].sort((left, right) => left.id.localeCompare(right.id));
}

export function agentUsesOrderedRoute(agent?: AgentRosterEntry): boolean {
  return Boolean(
    agentUsesGatewayRoute(agent) ||
      (agent?.credentialProvider === "openrouter" && agent.modelCatalog.models),
  );
}

export function agentUsesGatewayRoute(agent?: AgentRosterEntry): boolean {
  return agent?.modelCatalog.state === "gateway_proven";
}

function routingLabel(classification: AgentRosterEntry["routing"]["classification"]): string {
  if (classification === "subscription-cli") return "subscription CLI";
  return classification.replaceAll("-", " ");
}

function mechanismLabel(
  mechanism: AgentRosterEntry["routing"]["routingMechanism"],
): string | undefined {
  if (!mechanism) return undefined;
  if (mechanism === "direct_litellm") return "direct LiteLLM";
  return mechanism.replaceAll("_", " ");
}

export function harnessOptionLabel(
  agent: AgentRosterEntry,
  reason?: string,
): string {
  const smoke = agent.routing.gatewaySmokeProven
    ? `gateway proven${agent.routing.gatewaySmokeModel ? ` via ${agent.routing.gatewaySmokeModel}` : ""}`
    : "smoke unproven";
  const providers = agent.routing.acceptedProviders.length
    ? `source accepts ${agent.routing.acceptedProviders.join(", ")}; ${smoke}`
    : (agent.credentialProvider ?? "no proven provider");
  const route = routingLabel(agent.routing.classification);
  const mechanism = mechanismLabel(agent.routing.routingMechanism);
  const evidence =
    agent.routing.evidenceFreshness === "fresh"
      ? ""
      : agent.routing.evidenceFreshness === "stale"
        ? ` · stale evidence${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`
        : ` · evidence unavailable${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`;
  return `${agent.name} — ${providers} · ${route}${mechanism ? ` · ${mechanism}` : ""}${evidence}${reason ? ` — ${reason}` : ""}`;
}
