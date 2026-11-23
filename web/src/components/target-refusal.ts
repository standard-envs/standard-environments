import type { AgentRosterEntry, Credential, RunTargetSelection } from "@/contracts";
import { agentOffersByokModel, catalogUnavailableText, gatewayListLoaded, isByokRoute } from "@/lib/harness-routing";
import { cardRow } from "@/lib/harness-versions";

/** Why a gateway target cannot run its pick: the gateway is off, its list is unreadable or not
 *  loaded, or the key (by label) or the gateway does not offer the model (T14b, PR 2707 r2, r3). */
export function routeLacksModelRefusal(agent: AgentRosterEntry, target: RunTargetSelection): string {
  if (!target.providerModelId) return "The selected model is no longer offered on this route.";
  const route = ownKeyRoute(agent, target);
  const lacks = `does not offer ${target.providerModelId}; pick a model it lists or another key.`;
  // The roster sends no gateway list where the gateway is off or not offered to this caller.
  if (!route && !agent.gatewayModels) return "The platform gateway is not available on this harness; pick another key.";
  if (!route && agent.gatewayModels?.freshness === "unavailable") {
    return `The platform gateway: ${catalogUnavailableText(agent.gatewayModels.reason)}`;
  }
  if (!route && !gatewayListLoaded(agent)) {
    return "The platform gateway's model list has not loaded; try again shortly or pick another key.";
  }
  // The launch checks no gateway list (jobs.py), so a cut page's gap is refused as what it is (PR 2707 r4).
  if (!route && agent.gatewayModels?.truncated === true) {
    return `The platform gateway's list is cut short and does not show ${target.providerModelId}; pick a key that lists it or another model.`;
  }
  if (!route) return `The platform gateway ${lacks}`;
  const label = route.credentialLabel ?? "This key";
  if (route.catalog.freshness === "unavailable") {
    return `${label}: ${catalogUnavailableText(route.catalog.reason, route.provider)}`;
  }
  return `${label} ${lacks}`;
}

/** Why a key the vault holds cannot run here: the roster lists it no own-key route. */
const KEY_UNROUTED_REFUSAL = "The platform gateway has no route for the selected key on this harness.";

/** True when the vault, once loaded, still holds the target's key. */
function keySaved(target: RunTargetSelection, vault?: readonly Credential[]): boolean {
  return vault?.some((credential) => credential.id === target.credentialId) === true;
}

/** Why a saved key no route reaches cannot run: its own unusable reason, else that no route has it. */
function savedKeyRefusal(target: RunTargetSelection, vault?: readonly Credential[]): string | undefined {
  const saved = vault?.find((credential) => credential.id === target.credentialId);
  if (!saved) return undefined;
  return saved.usable ? KEY_UNROUTED_REFUSAL : (saved.unusableReason ?? "The selected credential is no longer usable.");
}

/** True when the target's key is one the roster no longer carries as an own-key route, native
 *  sign-in or the credential withSatisfyingCredential puts on a native pick (PR 2688 r3, r5). */
function credentialRemoved(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  vault?: readonly Credential[],
): boolean {
  // Review finding declined (PR 2700 follow-up): the vault decides once loaded (r1, r4); before it
  // loads, no list tells a removed key from a saved one, and either leaves this route unrunnable,
  // so the roster's answer stands. The native path is silent then only for lack of a roster answer.
  const id = target.credentialId;
  if (id === undefined || ownKeyRoute(agent, target) || keySaved(target, vault)) return false;
  return id !== agent.satisfyingCredentialId && !agent.credentialChoices?.some((choice) => choice.credentialId === id);
}

/** A gateway-routed target's key refusal, or null when it names no key or its key lists the pick. */
export function gatewayCredentialRefusal(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  vault?: readonly Credential[],
): string | null {
  if (target.credentialId === undefined) return null;
  if (agentOffersByokModel(agent, target.providerModelId, target.credentialId)) return null;
  // An unrouted key the vault lacks is removed (PR 2688 r3). Review finding declined (PR 2700
  // follow-up): a self-hosted pick carrying a saved sign-in stays refused as PR 2688 r5 ruled,
  // with the vault's wording for a saved key rather than a run the gateway cannot make.
  if (!ownKeyRoute(agent, target)) {
    return savedKeyRefusal(target, vault) ?? "The selected credential is no longer available.";
  }
  return routeLacksModelRefusal(agent, target);
}

/** The own-key route a gateway target's credential names, or undefined on the platform gateway. */
export function ownKeyRoute(agent: AgentRosterEntry, target: RunTargetSelection) {
  if (target.gateway !== "litellm" || !target.credentialId) return undefined;
  return agent.modelRoutes?.find(
    (route) => isByokRoute(route) && route.credentialId === target.credentialId,
  );
}

/** A removed or unrouted key's refusal, named before an ordered-route or another key's refusal can
 *  hide it (PR 2700 r1, r2, follow-up); an unavailable harness's own reason comes first (r3). */
export function selectedKeyRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
  vaultCredentials?: readonly Credential[],
): string | undefined {
  for (const target of chosenTargets) {
    const agent = cardRow(roster, target);
    if (target.gateway !== "litellm" || agent?.state !== "available") continue;
    if (credentialRemoved(agent, target, vaultCredentials)) return "The selected credential is no longer available.";
    const savedRefusal = ownKeyRoute(agent, target) ? undefined : savedKeyRefusal(target, vaultCredentials);
    if (savedRefusal) return savedRefusal;
  }
  return undefined;
}
