import type { AgentRosterEntry } from "@/contracts";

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
