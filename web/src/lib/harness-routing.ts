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
    ? `source accepts ${agent.routing.acceptedProviders.join(", ")}; smoke unproven`
    : (agent.credentialProvider ?? "no proven provider");
  const route = routingLabel(agent.routing.classification);
  const evidence =
    agent.routing.evidenceFreshness === "fresh"
      ? ""
      : agent.routing.evidenceFreshness === "stale"
        ? ` · stale evidence${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`
        : ` · evidence unavailable${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`;
  return `${agent.name} — ${providers} · ${route}${evidence}${reason ? ` — ${reason}` : ""}`;
}
