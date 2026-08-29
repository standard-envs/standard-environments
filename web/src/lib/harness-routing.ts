import type { AgentRosterEntry } from "@/contracts";

function routingLabel(classification: AgentRosterEntry["routing"]["classification"]): string {
  if (classification === "subscription-cli") return "subscription CLI";
  return classification.replaceAll("-", " ");
}

export function harnessOptionLabel(
  agent: AgentRosterEntry,
  reason?: string,
): string {
  const providers = agent.routing.acceptedProviders.length
    ? agent.routing.acceptedProviders.join(", ")
    : (agent.credentialProvider ?? "no proven provider");
  const route = routingLabel(agent.routing.classification);
  const evidence =
    agent.routing.evidenceFreshness === "fresh"
      ? ""
      : agent.routing.evidenceFreshness === "stale"
        ? " · stale evidence"
        : " · evidence unavailable";
  return `${agent.name} — ${providers} · ${route}${evidence}${reason ? ` — ${reason}` : ""}`;
}
