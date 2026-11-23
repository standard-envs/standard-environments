"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { AgentSelector } from "@/components/agent-selector";
import { Button } from "@/components/ui/button";
import type {
  AgentRosterEntry,
  AgentVerdict,
  Credential,
  ModelEndpoint,
  RunTargetSelection,
  UnreadableAgent,
  CredentialProvider,
} from "@/contracts";
import {
  fetchOpenRouterModelSearch,
  type CredentialModelListing,
  type JudgeSourceCatalog,
  type SandboxProvider,
} from "@/data/client";
import {
  type PlatformRunSubject,
  queryKeys,
  usePickerRoster,
  useJudgeCatalog,
  usePlatformRun,
  useVault,
} from "@/data/hooks";
import {
  credentialsForJudge,
  judgeConfigurationRefusal,
  judgeRouteRefusal,
  defaultJudgeLevel,
  judgeLevel,
  judgeLevels,
  selectPreferredCredential,
  startConfiguredRun,
} from "@/data/run-setup";
import { providerLabel } from "@/lib/credential-catalog";
import {
  byokModelProvider,
  nativeCatalogOffers,
  agentOffersGatewayModel,
  agentOffersByokModel,
  agentOffersSelfHostedModel,
  agentUsesGatewayRoute,
  agentUsesOrderedRoute,
  gatewayModelId,
  gatewayPickPastPage,
  agentForCredential,
  catalogUnavailableReasonLabel,
  catalogUnavailableText,
  credentialChoicesCap,
  credentialListingRefusal,
  isByokRoute,
  nativeListIsWhole,
  rosterWithListings,
  studioLoadNoticeText,
  studioLoadNotices,
  studioLoadRefusal,
  withSatisfyingCredential,
} from "@/lib/harness-routing";
import { cardRow, cardRowKey, rowKeyOf, listingStalledMessage } from "@/lib/harness-versions";
import { launchOptionRefusal, pickedCatalogModel } from "@/lib/launch-options";

const GATE_PROBE_AGENTS = new Set(["nop", "oracle"]);
const NO_TARGET_REFUSAL = "Select at least one harness to start a run.";
const NO_LONGER_OFFERED_REFUSAL = "no longer offered";
const NO_CONFIRMED_DELISTED: ReadonlySet<string> = new Set();
const NO_CHOSEN_TARGETS: readonly RunTargetSelection[] = [];

/** Composite key for a confirmed-delisted target (ticket 169, Codex thread
 *  PRRT_kwDOT8sw5c6fmk6r) -- scoped per harness so ids never collide. */
function delistedTargetKey(harness: string, providerModelId: string): string {
  return `${harness}::${providerModelId}`;
}

/** A gateway pick past the embedded page that an exact lookup found delisted; the
 *  route's retained smoke model is never one, its proof being the route's (193). */
function gatewayPickDelisted(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  confirmedDelisted: ReadonlySet<string>,
): boolean {
  return (
    target.providerModelId !== undefined &&
    target.providerModelId !== gatewayModelId(agent) &&
    gatewayPickPastPage(agent, target.providerModelId, target.gateway) &&
    confirmedDelisted.has(delistedTargetKey(target.harness, target.providerModelId))
  );
}

function initialTarget(agent: AgentRosterEntry): RunTargetSelection | null {
  if (agent.state !== "available" || GATE_PROBE_AGENTS.has(agent.name)) return null;
  const liveModels = agent.modelCatalog.models;
  const providerModelId = liveModels
    ? agent.modelCatalog.freshness === "fresh"
      ? liveModels.find((model) => model.available)?.providerModelId
      : undefined
    : agent.modelCatalog.choices[0];
  if (liveModels && !providerModelId) return null;
  const gateway =
    agent.modelCatalog.state === "gateway_proven" ? "litellm" : undefined;
  const gatewayRouted = agentUsesGatewayRoute(agent, providerModelId, gateway);
  return {
    harness: agent.name,
    ...(providerModelId ? { providerModelId } : {}),
    ...(gatewayRouted ? { gateway: "litellm" as const } : {}),
    ...(!gatewayRouted && agent.satisfyingCredentialId
      ? { credentialId: agent.satisfyingCredentialId }
      : {}),
    ...(!gatewayRouted && agent.satisfyingCredentialSource
      ? { credentialSource: agent.satisfyingCredentialSource }
      : {}),
  };
}

/** Why a gateway target cannot run its pick: its key's catalog is unreadable, or the key
 *  (by label) or the platform gateway does not offer the model (T14b). */
function routeLacksModelRefusal(agent: AgentRosterEntry, target: RunTargetSelection): string {
  if (!target.providerModelId) return "The selected model is no longer offered on this route.";
  const route = ownKeyRoute(agent, target);
  const lacks = `does not offer ${target.providerModelId}; pick a model it lists or another key.`;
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
function gatewayCredentialRefusal(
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
function ownKeyRoute(agent: AgentRosterEntry, target: RunTargetSelection) {
  if (target.gateway !== "litellm" || !target.credentialId) return undefined;
  return agent.modelRoutes?.find(
    (route) => isByokRoute(route) && route.credentialId === target.credentialId,
  );
}

/** The provider whose key this target's model needs and lacks, or undefined; a native
 * pick its own catalog lists is not one (OpenRouter shares `openai/` and `anthropic/` ids). */
function missingOwnKeyProvider(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
): CredentialProvider | undefined {
  const provider = byokModelProvider(agent, target.providerModelId);
  if (provider === undefined || target.providerModelId === undefined) return undefined;
  if (!target.gateway && nativeCatalogOffers(agent, target.providerModelId)) {
    return undefined;
  }
  if (agentOffersGatewayModel(agent, target.providerModelId, target.gateway)) {
    return undefined;
  }
  // Review finding shown invalid: a key chosen on a gateway route is not a missing credential.
  // runTargetRefusal names the model it lacks (routeLacksModelRefusal), and targetIsCurrent's
  // gateway checks below this call still return false for it, so neither caller lets it run (T14b).
  if (ownKeyRoute(agent, target)) return undefined;
  return agentOffersByokModel(agent, target.providerModelId, target.credentialId)
    ? undefined
    : provider;
}

function targetIsCurrent(
  roster: readonly AgentRosterEntry[],
  target: RunTargetSelection,
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): boolean {
  const rosterAgent = cardRow(roster, target);
  if (!rosterAgent || rosterAgent.state !== "available") return false;
  // Validate against the catalog of the credential on the target (PR 379).
  const agent = agentForCredential(
    rosterAgent,
    target.gateway ? undefined : target.credentialId,
  );
  if (missingOwnKeyProvider(agent, target) !== undefined) return false;
  const gatewayRouted = agentUsesGatewayRoute(
    agent,
    target.providerModelId,
    target.gateway,
    target.credentialId,
  );
  // A pick marked for the gateway is never judged, or sent, as a native run.
  if (target.gateway === "litellm" && !gatewayRouted) return false;
  if (
    gatewayRouted
      ? target.credentialId !== undefined &&
        !agentOffersByokModel(agent, target.providerModelId, target.credentialId)
      : nativeCredentialRefusal(agent, target, vaultCredentials) !== null
  ) {
    return false;
  }
  if (agentOffersSelfHostedModel(agent, target.providerModelId)) return true;
  if (gatewayRouted) {
    if (gatewayPickDelisted(agent, target, confirmedDelisted)) return false;
    return (
      agentOffersByokModel(agent, target.providerModelId, target.credentialId) ||
      agentOffersGatewayModel(agent, target.providerModelId, target.gateway) ||
      gatewayModelId(agent) === target.providerModelId
    );
  }
  const liveModels = agent.modelCatalog.models;
  if (liveModels) {
    // A pick proven fresh at its own source outranks a stale embedded
    // snapshot (PR 236, Greptile P1): only the pick's own freshness gates it.
    // A stored CLI list has no live source of its own: its release decides.
    const pickIsLiveFresh =
      target.modelFreshness === "fresh" && !agent.modelCatalog.userListed;
    if (
      (agent.modelCatalog.freshness !== "fresh" && !pickIsLiveFresh) ||
      !target.providerModelId
    ) {
      return false;
    }
    // Absent from this snapshot is not proof it doesn't exist (ticket 169
    // §2): only an explicit unavailable match makes a fresh pick stale.
    const model = liveModels.find(
      (candidate) => candidate.providerModelId === target.providerModelId,
    );
    if (model) return model.available;
    // A page-absent pick stays current until a live lookup confirms it
    // delisted (Codex thread PRRT_kwDOT8sw5c6fmk6r).
    return !confirmedDelisted.has(
      delistedTargetKey(target.harness, target.providerModelId),
    );
  }
  return target.providerModelId
    ? nativeCatalogOffers(agent, target.providerModelId)
    : agent.modelCatalog.choices.length === 0;
}

/** A native target names a credential whenever the roster has one; the vault
 *  picker may have chosen a non-default row (PR 346), so equality with the
 *  server's preferred id is not required. */
function nativeCredentialRefusal(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  vaultCredentials?: readonly Credential[],
): string | null {
  // A missing credential was filled from the roster upstream (488); one the
  // roster cannot fill is left to the model checks.
  if (!target.credentialId) return null;
  if (vaultCredentials === undefined) return null;
  const selected = vaultCredentials.find(
    (credential) => credential.id === target.credentialId,
  );
  if (!selected) {
    return "The selected credential is no longer available.";
  }
  if (!selected.usable) {
    return selected.unusableReason ?? "The selected credential is no longer usable.";
  }
  if (
    selected.provider !== agent.credentialProvider ||
    !agent.credentialKinds.includes(selected.kind)
  ) {
    return `The selected credential cannot run ${agent.name}.`;
  }
  if (
    credentialChoicesCap(agent, selected.provider) &&
    !agent.credentialChoices?.some(
      (choice) => choice.credentialId === target.credentialId,
    )
  ) {
    // Past the roster's cap there is no credential-scoped catalog to validate
    // against (CodeRabbit, PR 379).
    return `The selected credential is not offered for ${agent.name}; mark it default in Settings.`;
  }
  return null;
}

export function selectAvailableTargets(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): readonly RunTargetSelection[] {
  chosenTargets = withRosterCredentials(roster, chosenTargets);
  if (chosenTargets.length === 0) {
    let fallback: RunTargetSelection | null = null;
    for (const agent of roster) {
      const target = initialTarget(agent);
      if (!target) continue;
      if (agent.modelCatalog.models) return [target];
      fallback ??= target;
    }
    return fallback ? [fallback] : [];
  }
  const credentials = new Set(
    chosenTargets.map((target) => target.credentialId ?? ""),
  );
  if (credentials.size !== 1) return [];
  if (
    chosenTargets.length > 1 &&
    chosenTargets.some(
      (target) =>
        !agentUsesOrderedRoute(
          cardRow(roster, target),
          target,
        ),
    )
  ) {
    return [];
  }
  return chosenTargets.every((target) =>
    targetIsCurrent(roster, target, confirmedDelisted, vaultCredentials),
  )
    ? chosenTargets
    : [];
}

/** What the selector reads: verdicts for options, full rows for picked agents. */
export interface PickerView {
  readonly agents: readonly AgentVerdict[];
  readonly rows: ReadonlyMap<string, AgentRosterEntry>;
  readonly rowErrors: ReadonlyMap<string, Error>;
  readonly unreadable: readonly UnreadableAgent[];
}

/** A target is judged only against its full row: until it arrives the run
 *  waits, and a failed read is the refusal. */
export function pickedRowRefusal(
  targets: readonly RunTargetSelection[],
  rows: ReadonlyMap<string, AgentRosterEntry>,
  rowErrors: ReadonlyMap<string, Error>,
): string | null {
  for (const target of targets) {
    if (rows.has(cardRowKey(target))) continue;
    const error = rowErrors.get(cardRowKey(target));
    return error
      ? `${target.harness}: ${error.message}`
      : `Loading ${target.harness}'s models…`;
  }
  return null;
}

export function resolveRunTargets(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[] | null,
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): readonly RunTargetSelection[] {
  if (chosenTargets === null || chosenTargets.length === 0) return [];
  return selectAvailableTargets(
    roster,
    chosenTargets,
    confirmedDelisted,
    vaultCredentials,
  );
}

export function withRosterCredentials(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
): readonly RunTargetSelection[] {
  return targets.map((target) =>
    withSatisfyingCredential(
      cardRow(roster, target),
      target,
    ),
  );
}

export function resolveRunTargetRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[] | null,
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): string | null {
  if (chosenTargets === null) return null;
  if (chosenTargets.length === 0) return NO_TARGET_REFUSAL;
  return runTargetRefusal(
    roster,
    chosenTargets,
    confirmedDelisted,
    vaultCredentials,
  );
}

export function runTargetRefusal(
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
  confirmedDelisted: ReadonlySet<string> = NO_CONFIRMED_DELISTED,
  vaultCredentials?: readonly Credential[],
): string | null {
  if (chosenTargets.length === 0) return null;
  chosenTargets = withRosterCredentials(roster, chosenTargets);
  if (
    chosenTargets.length > 1 &&
    chosenTargets.some((target) => Object.keys(target.options ?? {}).length > 0)
  ) {
    return "Launch options apply to a single target.";
  }
  const credentials = new Set(
    chosenTargets.map((target) => target.credentialId ?? ""),
  );
  if (credentials.size !== 1) {
    return "All ordered targets must use one credential.";
  }
  // Name a removed or unrouted key before an ordered-route or another key's refusal can hide it
  // (PR 2700 r1, r2, follow-up); an unavailable harness lists no key routes, so its reason comes first (r3).
  for (const target of chosenTargets) {
    const agent = cardRow(roster, target);
    if (target.gateway !== "litellm" || agent?.state !== "available") continue;
    if (credentialRemoved(agent, target, vaultCredentials)) return "The selected credential is no longer available.";
    const savedRefusal = ownKeyRoute(agent, target) ? undefined : savedKeyRefusal(target, vaultCredentials);
    if (savedRefusal) return savedRefusal;
  }
  if (
    chosenTargets.length > 1 &&
    chosenTargets.some((target) => {
      const agent = cardRow(roster, target);
      return (
        !agentUsesOrderedRoute(agent, target)
      );
    })
  ) {
    return "Ordered multi-harness runs require live server models.";
  }
  const gatewayTargets = chosenTargets.filter((target) =>
    agentUsesGatewayRoute(
      cardRow(roster, target),
      target.providerModelId,
      target.gateway,
      target.credentialId,
    ),
  );
  if (gatewayTargets.length > 0 && gatewayTargets.length !== chosenTargets.length) {
    return "A run cannot mix platform-gateway and BYO credential routes.";
  }
  if (
    gatewayTargets.length > 1 &&
    new Set(gatewayTargets.map((target) => target.providerModelId)).size !== 1
  ) {
    return "Platform-gateway targets must use one exact model.";
  }
  for (const target of chosenTargets) {
    const rosterAgent = cardRow(roster, target);
    if (!rosterAgent) return "The selected harness is no longer in the server roster.";
    if (rosterAgent.state !== "available") return rosterAgent.reason ?? "unavailable";
    const agent = agentForCredential(
      rosterAgent,
      target.gateway ? undefined : target.credentialId,
    );
    if (agent.credentialChoiceRequired && !target.gateway && !target.credentialId) {
      return `Choose a credential for ${agent.name}.`;
    }
    const byokProvider = missingOwnKeyProvider(agent, target);
    if (byokProvider !== undefined) {
      return `Select a credential for this ${providerLabel(byokProvider)} model.`;
    }
    const gatewayRouted = agentUsesGatewayRoute(
      agent,
      target.providerModelId,
      target.gateway,
      target.credentialId,
    );
    if (target.gateway === "litellm" && !gatewayRouted) {
      return routeLacksModelRefusal(agent, target);
    }
    if (gatewayRouted && gatewayPickDelisted(agent, target, confirmedDelisted)) {
      return NO_LONGER_OFFERED_REFUSAL;
    }
    const credentialRefusal = gatewayRouted
      ? gatewayCredentialRefusal(agent, target, vaultCredentials)
      : nativeCredentialRefusal(agent, target, vaultCredentials);
    if (credentialRefusal) {
      return credentialRefusal;
    }
    const optionRefusal = launchOptionRefusal(
      agent,
      target,
      pickedCatalogModel(agent, target, gatewayRouted),
      gatewayRouted,
      chosenTargets.length === 1,
    );
    if (optionRefusal) return optionRefusal;
    if (agentOffersSelfHostedModel(agent, target.providerModelId)) continue;
    if (gatewayRouted) continue;
    if (agent.modelCatalog.models) {
      // A pick proven fresh at its own source outranks a stale embedded
      // snapshot (PR 236, Greptile P1): skip the snapshot-wide freshness gate.
      // A stored CLI list has no live source of its own: its release decides.
      const pickIsLiveFresh =
        target.modelFreshness === "fresh" && !agent.modelCatalog.userListed;
      if (agent.modelCatalog.freshness !== "fresh" && !pickIsLiveFresh) {
        const reason = agent.modelCatalog.reason;
        return (
          catalogUnavailableReasonLabel(reason, agent.credentialProvider) ??
          reason ??
          "unavailable"
        );
      }
      if (
        !pickIsLiveFresh &&
        !agent.modelCatalog.models.some((candidate) => candidate.available)
      ) {
        return (
          agent.modelCatalog.models[0]?.availabilityReason ??
          "No models are currently available for this harness."
        );
      }
      if (!target.providerModelId) return "Pick a model to start the run.";
      const model = agent.modelCatalog.models.find(
        (candidate) => candidate.providerModelId === target.providerModelId,
      );
      if (model) {
        // Only an explicit unavailable match refuses a fresh-catalog pick
        // (ticket 169 §2) -- absence alone is handled below.
        if (!model.available) return model.availabilityReason ?? "unavailable";
      } else if (
        confirmedDelisted.has(
          delistedTargetKey(target.harness, target.providerModelId),
        )
      ) {
        // A live lookup confirmed this id no longer exists upstream (Codex
        // thread PRRT_kwDOT8sw5c6fmk6r) -- page-absence alone stayed silent.
        return NO_LONGER_OFFERED_REFUSAL;
      } else if (nativeListIsWhole(agent)) {
        // Review findings shown invalid: a stored user list belongs to one credential, which
        // withSatisfyingCredential has put on the target, and no release is named without a pin.
        // targetIsCurrent keeps this pick on purpose so the card holds it; Run setup and plugins
        // both refuse on pickRefusal first (PR 2688 r1).
        const release = target.harnessVersion ? ` ${target.harnessVersion}` : "";
        return `${agent.name}${release} does not offer ${target.providerModelId} with this credential; pick a model it lists.`;
      }
    } else if (!target.providerModelId) {
      if (agent.modelCatalog.choices.length > 0) {
        return "Pick a model to start the run.";
      }
    } else if (!nativeCatalogOffers(agent, target.providerModelId)) {
      return "The selected model is no longer in the server roster.";
    }
  }
  return null;
}

/** Confirms an absent pick still exists upstream, one live lookup per id
 *  per roster refresh (Codex thread PRRT_kwDOT8sw5c6fmk6r); never blocks. */
export function useDelistedTargetConfirmation(
  devUserId: string,
  roster: readonly AgentRosterEntry[],
  chosenTargets: readonly RunTargetSelection[],
): ReadonlySet<string> {
  const [confirmedDelisted, setConfirmedDelisted] =
    useState<ReadonlySet<string>>(NO_CONFIRMED_DELISTED);
  const checkedRef = useRef<Set<string>>(new Set());

  useEffect(() => {
    // A roster refresh invalidates prior dedupe: a delisted model can come
    // back, and a fresh one can vanish.
    checkedRef.current = new Set();
  }, [roster]);

  useEffect(() => {
    let cancelled = false;
    for (const target of chosenTargets) {
      if (!target.providerModelId) continue;
      const rosterAgent = cardRow(roster, target);
      if (!rosterAgent) continue;
      const agent = agentForCredential(rosterAgent, target.gateway ? undefined : target.credentialId);
      // Code review, 2026-10-07: the lookup reads OpenRouter's list only, and that is
      // enough. The roster puts other providers' registered rows first in the page
      // (59 of 200 on that date), so a pick past it came from the OpenRouter search.
      // This stops holding if registrations ever pass the page size.
      const pastGatewayPage =
        gatewayPickPastPage(agent, target.providerModelId, target.gateway) &&
        // Code review, 2026-10-07: the retained smoke model is not looked up. Its proof
        // is the route's, not the list's, the rule the picker keeps for it (193); it is
        // offered whether or not the page lists it, so this only keeps that rule.
        gatewayModelId(agent) !== target.providerModelId;
      const liveModels = agent.modelCatalog.models;
      const pastNativePage =
        agent.credentialProvider === "openrouter" &&
        liveModels !== undefined &&
        !liveModels.some(
          (candidate) => candidate.providerModelId === target.providerModelId,
        );
      if (!pastGatewayPage && !pastNativePage) continue;
      const key = delistedTargetKey(target.harness, target.providerModelId);
      if (checkedRef.current.has(key)) continue;
      checkedRef.current.add(key);
      fetchOpenRouterModelSearch({
        q: target.providerModelId,
        limit: 1,
      })
        .then((result) => {
          if (cancelled) return;
          // Only a fresh catalog can say a model is gone; a stale or unavailable
          // one proves nothing, like a network failure.
          if (result.freshness === "unavailable" || result.freshness === "stale") return;
          const stillOffered = result.items.some(
            (item) => item.providerModelId === target.providerModelId,
          );
          // A restored model clears its delisting (PR 236, Greptile P1).
          setConfirmedDelisted((current) => {
            if (current.has(key) === !stillOffered) return current;
            const next = new Set(current);
            if (stillOffered) next.delete(key);
            else next.add(key);
            return next;
          });
        })
        .catch(() => {
          // Network failure proves nothing -- keep the permissive default.
        });
    }
    return () => {
      cancelled = true;
    };
  }, [devUserId, roster, chosenTargets]);

  return confirmedDelisted;
}

/** The picker's roster, its one resolved target and why that pick cannot run, as the run
 *  form reads them; the plugin settings page passes `pluginPicks` for a plugin run's roster. */
export function useTargetPick(
  devUserId: string,
  chosenTargets: readonly RunTargetSelection[] | null,
  credentialListings: ReadonlyMap<string, CredentialModelListing>,
  vaultCredentials: readonly Credential[] | undefined,
  pluginPicks = false,
) {
  const agents = usePickerRoster(devUserId, chosenTargets ?? NO_CHOSEN_TARGETS, pluginPicks);
  // The picker's live listings ride the roster (424, Codex r6), so route
  // recognition, target validation and defaults all see the same catalog.
  const roster = useMemo(
    () => rosterWithListings([...agents.rows.values()], credentialListings),
    [agents.rows, credentialListings],
  );
  const picker = useMemo<PickerView>(
    () => ({
      agents: agents.verdicts,
      rows: new Map(roster.map((agent) => [rowKeyOf(agent), agent])),
      rowErrors: agents.rowErrors,
      unreadable: agents.unreadable,
    }),
    [agents.verdicts, agents.rowErrors, agents.unreadable, roster],
  );
  const confirmedDelisted = useDelistedTargetConfirmation(
    devUserId,
    roster,
    chosenTargets ?? NO_CHOSEN_TARGETS,
  );
  const selectedTargets = useMemo(
    () => resolveRunTargets(roster, chosenTargets, confirmedDelisted, vaultCredentials),
    [chosenTargets, roster, confirmedDelisted, vaultCredentials],
  );
  const pickRefusal = useMemo(
    () =>
      pickedRowRefusal(chosenTargets ?? NO_CHOSEN_TARGETS, agents.rows, agents.rowErrors) ??
      resolveRunTargetRefusal(roster, chosenTargets, confirmedDelisted, vaultCredentials) ??
      credentialListingRefusal(roster, selectedTargets, credentialListings),
    [
      agents.rowErrors,
      agents.rows,
      chosenTargets,
      confirmedDelisted,
      credentialListings,
      vaultCredentials,
      roster,
      selectedTargets,
    ],
  );
  return { agents, roster, picker, selectedTargets, pickRefusal };
}

export function useRunSetupController(
  subject: PlatformRunSubject,
  devUserId: string,
  initialJobId?: string,
) {
  const [chosenTargets, setChosenTargets] = useState<
    readonly RunTargetSelection[] | null
  >(null);
  // The picker's live per-credential listings (ticket 424): the launch gate
  // refuses a target whose credential's own listing came back unavailable.
  const [credentialListings, setCredentialListings] = useState<
    ReadonlyMap<string, CredentialModelListing>
  >(new Map());
  const [sandboxProvider, setSandboxProvider] =
    useState<SandboxProvider>("docker");
  const [sandboxDiskGb, setSandboxDiskGb] = useState<number | undefined>();
  const judge = useJudgeSetup(devUserId);
  const {
    judgeSources,
    vaultCredentials,
    endpoints,
    endpointsError,
    judgeBackend,
    judgeModel,
    judgeEffort,
    judgeCredentialId,
    judgeCatalogRefusal,
  } = judge;
  // Undefined until GET /credentials has answered: an unloaded vault must
  // never read as an empty one, which would refuse every native credential.
  // Cached rows survive a later refetch error; only a vault that never
  // answered is no snapshot (Codex, PR 346).
  const credentialSnapshot = vaultCredentials;
  const run = usePlatformRun(subject, devUserId, initialJobId);
  const { agents, roster, picker, selectedTargets, pickRefusal } = useTargetPick(
    devUserId,
    chosenTargets,
    credentialListings,
    credentialSnapshot,
  );
  const targetRefusal = useMemo(
    () =>
      pickRefusal ??
      studioLoadRefusal(roster, selectedTargets, endpoints, undefined, endpointsError) ??
      judgeCatalogRefusal ??
      judgeConfigurationRefusal(
        judgeSources,
        judgeBackend,
        judgeModel,
        judgeEffort,
        judgeCredentialId,
      ) ??
      judgeRouteRefusal(
        judgeSources,
        judgeBackend,
        roster,
        selectedTargets,
        judgeCredentialId,
      ),
    [
      pickRefusal,
      endpoints,
      endpointsError,
      selectedTargets,
      judgeBackend,
      judgeCatalogRefusal,
      judgeCredentialId,
      judgeEffort,
      judgeModel,
      judgeSources,
      roster,
    ],
  );
  const setTarget = useCallback(
    (next: RunTargetSelection | null) => setChosenTargets(next ? [next] : []),
    [],
  );
  const start = useCallback(() => {
    const request = startConfiguredRun({
      roster,
      selectedTargets,
      judgeSources,
      judgeBackend,
      judgeModel,
      judgeEffort,
      judgeCredentialId,
      judgeCatalogRefusal,
      sandboxProvider,
      sandboxDiskGb,
      start: run.start,
    });
    void request?.catch(() => undefined);
  }, [
    judgeBackend,
    judgeCatalogRefusal,
    judgeCredentialId,
    judgeEffort,
    judgeModel,
    judgeSources,
    roster,
    run.start,
    sandboxDiskGb,
    sandboxProvider,
    selectedTargets,
  ]);

  const targetStudioLoadNotices = useMemo(
    () => studioLoadNotices(roster, selectedTargets, endpoints, judgeModel),
    [roster, selectedTargets, endpoints, judgeModel],
  );

  return {
    run,
    roster,
    picker,
    agentsLoading: agents.isPending,
    agentsError: agents.error,
    loadAgentModels: agents.loadAgentModels,
    ...judge,
    chosenTargets,
    selectedTargets,
    targetRefusal,
    targetStudioLoadNotices,
    sandboxProvider,
    setSandboxProvider,
    sandboxDiskGb,
    setSandboxDiskGb,
    setTarget,
    setCredentialListings,
    start,
  };
}

export function useJudgeSetup(devUserId: string) {
  const queryClient = useQueryClient();
  const [judgeBackend, setJudgeBackend] = useState("");
  const [judgeModel, setJudgeModel] = useState("");
  const [judgeEffortChoice, setJudgeEffort] = useState("");
  const [judgeCredentialChoice, setJudgeCredentialChoice] = useState<
    string | null
  >(null);
  const vault = useVault(devUserId);
  const judgeCatalog = useJudgeCatalog(devUserId);
  const catalogSources = useMemo(
    () => judgeCatalog.data ?? [],
    [judgeCatalog.data],
  );
  const judgeChoices = useMemo(
    () => vault.resources.credentials ?? [],
    [vault.resources.credentials],
  );
  const sourceByJudge = useMemo(
    () => new Map(catalogSources.map((source) => [source.id, source])),
    [catalogSources],
  );
  const providerJudgeCredentials = useMemo(
    () => credentialsForJudge(judgeChoices, sourceByJudge.get(judgeBackend)),
    [judgeBackend, judgeChoices, sourceByJudge],
  );
  const usableJudgeCredentials = useMemo(
    () => providerJudgeCredentials.filter((credential) => credential.usable),
    [providerJudgeCredentials],
  );
  const judgeCredentialId =
    judgeCredentialChoice === null
      ? (selectPreferredCredential(usableJudgeCredentials)?.id ?? "")
      : usableJudgeCredentials.some(
            (credential) => credential.id === judgeCredentialChoice,
          )
        ? judgeCredentialChoice
        : "";
  // The picked credential's own listing, so a refused sibling key cannot hide it.
  const selectedCatalog = useJudgeCatalog(devUserId, judgeCredentialId);
  const judgeSources = selectedCatalog.data ?? catalogSources;
  // Every reader (the control, a summary, the request) sees the level the judge runs at.
  const judgeEffort = judgeLevel(
    judgeSources.find((source) => source.id === judgeBackend),
    judgeModel,
    judgeEffortChoice,
  );
  const setJudgeCredentialId = useCallback((credentialId: string) => {
    setJudgeCredentialChoice(credentialId);
  }, []);
  const pickJudgeBackend = useCallback(
    (backend: string) => {
      setJudgeBackend(backend);
      setJudgeModel("");
      setJudgeEffort("");
      const matches = credentialsForJudge(
        judgeChoices,
        sourceByJudge.get(backend),
      ).filter((credential) => credential.usable);
      setJudgeCredentialChoice(selectPreferredCredential(matches)?.id ?? null);
    },
    [judgeChoices, sourceByJudge],
  );
  const pickJudgeModel = useCallback((model: string) => {
    setJudgeModel(model);
    setJudgeEffort("");
  }, []);
  const retryJudgeCredentials = useCallback(
    () =>
      queryClient.refetchQueries({
        queryKey: queryKeys.credentials(devUserId),
        exact: true,
      }),
    [devUserId, queryClient],
  );
  /** Retry both judge views with a fresh wait for their credential. */
  const retryJudgeCatalog = () => Promise.all([
    judgeCatalog.refetch(),
    ...(judgeCredentialId ? [selectedCatalog.refetch()] : []),
  ]);
  // The picked credential's listing is the one launch reads, so its refresh and a
  // failed refresh gate launch too, cached rows or not.
  const picked = judgeCredentialId !== "";
  const judgeCatalogLoading =
    (judgeCatalog.data === undefined && judgeCatalog.isFetching) ||
    (picked && selectedCatalog.isFetching);
  const judgeCatalogError =
    judgeCatalog.data === undefined
      ? judgeCatalog.error
      : picked
        ? selectedCatalog.error
        : null;
  const judgeCatalogRefusal = judgeCatalogLoading
    ? "Wait for the judge catalog to load."
    : judgeCatalogError
      ? "Retry the judge catalog before launching."
      : null;

  return {
    judgeChoices,
    vaultCredentials: vault.resources.credentials,
    endpoints: vault.resources.endpoints,
    endpointsError: vault.endpointsError,
    judgeSources,
    judgeCatalogLoading,
    judgeCatalogError,
    judgeCatalogRefusal,
    retryJudgeCatalog,
    judgeBackend,
    pickJudgeBackend,
    judgeModel,
    pickJudgeModel,
    judgeEffort,
    setJudgeEffort,
    judgeCredentialId,
    setJudgeCredentialId,
    judgeCredentialsLoading: vault.isLoading,
    judgeCredentialsError: vault.error,
    retryJudgeCredentials,
  };
}

/** Picks the judge's credential, model and effort. */
export function JudgeControls({
  judgeCredentialId,
  onPickJudgeCredential,
  judgeBackend,
  onPickJudgeBackend,
  judgeModel,
  onPickJudgeModel,
  judgeEffort,
  onPickJudgeEffort,
  judgeChoices,
  judgeSources,
  judgeCatalogLoading = false,
  judgeCatalogError = null,
  onRetryJudgeCatalog,
  judgeCredentialsLoading = false,
  judgeCredentialsError = null,
  onRetryJudgeCredentials,
  disabled = false,
  judgeLocked = false,
}: {
  judgeCredentialId: string;
  onPickJudgeCredential: (id: string) => void;
  judgeBackend: string;
  onPickJudgeBackend: (backend: string) => void;
  judgeModel: string;
  onPickJudgeModel: (model: string) => void;
  judgeEffort: string;
  onPickJudgeEffort: (effort: string) => void;
  judgeChoices: readonly Credential[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeCatalogLoading?: boolean;
  judgeCatalogError?: Error | null;
  onRetryJudgeCatalog?: () => void;
  judgeCredentialsLoading?: boolean;
  judgeCredentialsError?: Error | null;
  onRetryJudgeCredentials?: () => void;
  disabled?: boolean;
  /** A campaign's judge, model and level are fixed; the credential stays the pledger's. */
  judgeLocked?: boolean;
}) {
  const judgeSource = judgeSources.find((source) => source.id === judgeBackend);
  const judgeModelChoices = judgeSource?.models ?? [];
  const judgeLevelChoices = judgeLevels(judgeSource, judgeModel);
  const judgeCredentialChoices = credentialsForJudge(judgeChoices, judgeSource);
  const soleJudgeCredential = judgeCredentialChoices[0];
  const soleUsableCredentialIsSelected =
    judgeCredentialChoices.length === 1 &&
    soleJudgeCredential?.usable &&
    soleJudgeCredential.id === judgeCredentialId;
  const showJudgeCredentialSelector =
    judgeCredentialChoices.length > 0 && !soleUsableCredentialIsSelected;

  return (
    <fieldset className="contents" aria-label="Judge configuration" disabled={disabled}>
      <label className="grid gap-1 font-mono text-[10.5px] text-faint">
        judge
        <select
          className="input"
          // Review finding shown invalid: `/judges/models` sends a row for every judge
          // provider, so a campaign's locked judge always has its option here.
          disabled={judgeLocked || judgeCatalogLoading || Boolean(judgeCatalogError)}
          value={judgeBackend}
          onChange={(event) => onPickJudgeBackend(event.target.value)}
        >
          <option value="">none — judge-graded runs finish unscored</option>
          {judgeSources.map((source) => (
            <option
              key={source.id}
              value={source.id}
              disabled={Boolean(source.disabledReason)}
              title={source.disabledReason}
            >
              {source.label}
              {source.disabledReason ? ` — ${source.disabledReason}` : ""}
            </option>
          ))}
        </select>
      </label>
      {judgeCatalogLoading ? (
        <span className="font-mono text-[10px] text-faint">
          loading judge catalog…
        </span>
      ) : null}
      {!judgeCatalogLoading && judgeCatalogError ? (
        <div className="flex items-center gap-2">
          <span role="alert" className="font-mono text-[10px] text-err">
            Failed to load judge catalog: {judgeCatalogError.message}
          </span>
          {onRetryJudgeCatalog ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onRetryJudgeCatalog}
            >
              Retry judge catalog
            </Button>
          ) : null}
        </div>
      ) : null}
      {judgeBackend ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          judge model
          <select
            className="input"
            disabled={judgeLocked}
            value={judgeModel}
            onChange={(event) => onPickJudgeModel(event.target.value)}
          >
            <option value="">choose a judge model…</option>
            {/* A campaign's model stays shown to a viewer whose own catalog cannot list it. */}
            {/* Review finding shown invalid: the form still refuses a joiner whose judge
                credential cannot list this model, since that credential cannot run it. */}
            {judgeLocked && judgeModel && !judgeModelChoices.some((model) => model.slug === judgeModel) ? (
              <option value={judgeModel}>{judgeModel}</option>
            ) : null}
            {judgeModelChoices.map((model) => (
              <option key={model.slug} value={model.slug}>
                {model.slug}
                {judgeBackend === "agy" && model.efforts.length
                  ? ` (effort ${model.efforts[0]})`
                  : ""}
              </option>
            ))}
          </select>
          {judgeSource?.state === "live" && judgeSource.credentialRequired ? (
            <span className="text-[10px] text-faint">live from the account catalog</span>
          ) : null}
          {judgeSource?.state === "live" && !judgeSource.credentialRequired ? (
            <span className="text-[10px] text-faint">
              certified models from your servers, via the platform gateway
            </span>
          ) : null}
          {judgeSource?.state === "unavailable" ? (
            <span className="grid gap-1 text-[10px] text-warn">
              <span>{judgeSource.reason === "listing"
                ? judgeSource.listingWait?.stalled
                  ? listingStalledMessage(judgeSource.id)
                  : "Listing judge models from this sign-in…"
                : `catalog unavailable${judgeSource.reason ? ` — ${judgeSource.reason}` : ""}`}</span>
              {judgeSource.reason === "listing" && onRetryJudgeCatalog && !judgeCatalogError ? (
                <Button type="button" variant="ghost" size="sm" onClick={onRetryJudgeCatalog}>
                  Retry judge catalog
                </Button>
              ) : null}
            </span>
          ) : null}
        </label>
      ) : null}
      {judgeModel && judgeLevelChoices.length ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          judge effort
          <select
            className="input"
            disabled={judgeLocked}
            value={judgeEffort || defaultJudgeLevel(judgeSource, judgeModel)}
            onChange={(event) => onPickJudgeEffort(event.target.value)}
          >
            {/* A pick a catalog refresh removed stays shown, so the refusal names what is seen. */}
            {judgeEffort && !judgeLevelChoices.includes(judgeEffort) ? (
              <option value={judgeEffort} disabled>
                {judgeEffort} (no longer offered)
              </option>
            ) : null}
            {judgeLevelChoices.map((effort) => (
              <option key={effort} value={effort}>
                {effort}
              </option>
            ))}
          </select>
        </label>
      ) : null}
      {judgeBackend && showJudgeCredentialSelector ? (
        <label className="grid gap-1 font-mono text-[10.5px] text-faint">
          judge credential
          <select
            className="input"
            value={judgeCredentialId}
            onChange={(event) => onPickJudgeCredential(event.target.value)}
          >
            <option value="">choose a judge credential…</option>
            {judgeCredentialChoices.map((credential) => (
              <option
                key={credential.id}
                value={credential.id}
                disabled={!credential.usable}
                title={credential.usable ? undefined : credential.unusableReason}
              >
                {credential.label} ({credential.provider})
                {credential.usable
                  ? ""
                  : ` — ${credential.unusableReason ?? credential.health}`}
              </option>
            ))}
          </select>
        </label>
      ) : null}
      {judgeBackend && soleUsableCredentialIsSelected ? (
        <span className="font-mono text-[10px] text-faint">
          judge credential: {soleJudgeCredential.label} ({soleJudgeCredential.provider})
        </span>
      ) : null}
      {judgeBackend && judgeCredentialsLoading ? (
        <span className="font-mono text-[10px] text-faint">
          loading judge credentials…
        </span>
      ) : null}
      {judgeBackend && !judgeCredentialsLoading && judgeCredentialsError ? (
        <div className="flex items-center gap-2">
          <span role="alert" className="font-mono text-[10px] text-err">
            Failed to load judge credentials: {judgeCredentialsError.message}
          </span>
          {onRetryJudgeCredentials ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={onRetryJudgeCredentials}
            >
              Retry judge credentials
            </Button>
          ) : null}
        </div>
      ) : null}
      {judgeBackend &&
      judgeSource?.credentialRequired !== false &&
      !judgeCredentialsLoading &&
      !judgeCredentialsError &&
      judgeCredentialChoices.length === 0 ? (
        <span className="font-mono text-[10px] text-warn">
          no {judgeSource?.credentialProvider ?? judgeBackend} credential in the vault —
          register one in settings
        </span>
      ) : null}
    </fieldset>
  );
}

/** What the run-on select needs from a registry lane (the API's lane record shape). */
/** Boot disk bounds the API enforces (`SandboxSelection.disk_gb`, ticket 415). */
export const BOOT_DISK_GB = { min: 30, max: 2000 } as const;

export function bootDiskRefusal(diskGb: number | undefined): string | null {
  if (diskGb === undefined) return null;
  return diskGb >= BOOT_DISK_GB.min && diskGb <= BOOT_DISK_GB.max
    ? null
    : `Boot disk must be ${BOOT_DISK_GB.min} to ${BOOT_DISK_GB.max} GB.`;
}

export interface ExecutionLaneOption {
  readonly provider: string;
  readonly description: string;
  readonly ready: boolean;
  readonly canPrepare?: boolean;
  readonly reason?: string | null;
  /** True when the lane boots a VM disk a launch may size (415). */
  readonly sizesBootDisk?: boolean;
}

/** Keep single-task agent, grading and execution choices visible before launch. */
export function EmptyRun({
  picker,
  agentsLoading,
  agentsError,
  loadAgentModels,
  target,
  onTargetChange,
  onCredentialListingsChange,
  devUserId,
  credentials,
  endpoints,
  sandboxProvider,
  onPickSandbox,
  sandboxDiskGb,
  onPickSandboxDiskGb,
  lanes,
  lanesLoading,
  lanesError,
  judgeCredentialId,
  onPickJudgeCredential,
  judgeBackend,
  onPickJudgeBackend,
  judgeModel,
  onPickJudgeModel,
  judgeEffort,
  onPickJudgeEffort,
  judgeChoices,
  judgeSources,
  judgeCatalogLoading,
  judgeCatalogError,
  onRetryJudgeCatalog,
  judgeCredentialsLoading,
  judgeCredentialsError,
  onRetryJudgeCredentials,
  onRun,
  disabled,
  status,
  jobError,
  unavailableReason,
}: {
  picker: PickerView;
  /** True while the roster query is still in flight (distinct from a
   *  resolved, possibly-empty roster). */
  agentsLoading?: boolean;
  agentsError?: Error | null;
  target: RunTargetSelection | null;
  onTargetChange: (target: RunTargetSelection | null) => void;
  /** Mirrors the picker's per-credential listings to the launch gate (424). */
  onCredentialListingsChange?: (
    listings: ReadonlyMap<string, CredentialModelListing>,
  ) => void;
  /** Reads a picked harness in full, naming a sign-in (`usePickerRoster`). */
  loadAgentModels: (
    name: string,
    credentialId?: string,
    version?: string,
  ) => Promise<AgentRosterEntry>;
  /** Enables the OpenRouter model picker's live search (ticket 169). */
  devUserId?: string;
  credentials?: readonly Credential[];
  endpoints?: readonly ModelEndpoint[];
  sandboxProvider: SandboxProvider;
  onPickSandbox: (provider: SandboxProvider) => void;
  /** GCP Batch boot disk (GB); the input shows only with a handler (415). */
  sandboxDiskGb?: number;
  onPickSandboxDiskGb?: (gb: number | undefined) => void;
  /** The server's lane registry; the select offers exactly these. */
  lanes: readonly ExecutionLaneOption[];
  /** True while the readiness query is still in flight -- `lanes` reads
   *  empty then too, and that must not read as "no unready lanes". */
  lanesLoading?: boolean;
  lanesError?: Error | null;
  judgeCredentialId: string;
  onPickJudgeCredential: (id: string) => void;
  judgeBackend: string;
  onPickJudgeBackend: (backend: string) => void;
  judgeModel: string;
  onPickJudgeModel: (model: string) => void;
  judgeEffort: string;
  onPickJudgeEffort: (effort: string) => void;
  judgeChoices: readonly Credential[];
  judgeSources: readonly JudgeSourceCatalog[];
  judgeCatalogLoading?: boolean;
  judgeCatalogError?: Error | null;
  onRetryJudgeCatalog?: () => void;
  judgeCredentialsLoading?: boolean;
  judgeCredentialsError?: Error | null;
  onRetryJudgeCredentials?: () => void;
  onRun: () => void;
  disabled: boolean;
  status?: string;
  jobError?: string | null;
  unavailableReason?: string | null;
}) {
  const running = status === "pending" || status === "running";

  // 423: the worker loads an unloaded Studio target; say what loads and what it evicts.
  const loadNotices = useMemo(
    () =>
      studioLoadNotices(
        [...picker.rows.values()],
        target ? [target] : [],
        endpoints,
        judgeModel,
      ),
    [picker.rows, target, endpoints, judgeModel],
  );
  const loadNoticeText = loadNotices.length > 0
    ? loadNotices.map(studioLoadNoticeText).join(" ")
    : null;

  const selectedLane = lanes.find((lane) => lane.provider === sandboxProvider);
  // Missing readiness (pending or failed query) must block Run, not read as
  // ready -- an empty `lanes` list is indistinguishable from "all unready".
  const lanesUnknown = Boolean(lanesLoading) || Boolean(lanesError) || lanes.length === 0;
  // A failed refetch must block Run even if a cached lane still reads ready
  // (229d): `lanesUnknown` alone was computed but never gated the button.
  const selectedLaneBlocked = lanesUnknown || !(selectedLane?.ready || selectedLane?.canPrepare);
  const diskRefusal = selectedLane?.sizesBootDisk
    ? bootDiskRefusal(sandboxDiskGb)
    : null;
  const selectedLaneReason = selectedLaneBlocked
    ? (selectedLane?.reason ??
      (lanesError
        ? lanesError.message || "Execution lane readiness failed to load."
        : lanesUnknown
          ? "Checking execution lane readiness…"
          : "Selected execution lane is unavailable."))
    : null;

  return (
    <div className="grid min-h-0 flex-1 place-content-center-safe justify-items-center gap-3 overflow-y-auto p-10 text-center text-faint">
      <div className="text-[26px] opacity-35">◈</div>
      <h3 className="text-sm font-medium text-muted">
        {running ? "Run in progress" : "Set up a run"}
      </h3>
      {!running && status === "failed" ? (
        <p className="max-w-[340px] font-mono text-[10.5px] text-err">
          last run failed{jobError ? `: ${jobError}` : ""}
        </p>
      ) : null}
      {running ? (
        <p className="max-w-[270px] text-[12.5px] leading-relaxed">
          Harbor is running this task. Its trial will open when ingestion
          finishes.
        </p>
      ) : (
        <div className="grid w-[340px] gap-5 text-left">
          {agentsError ? (
            <p role="alert" className="font-mono text-[10.5px] text-err">
              Failed to load harnesses: {agentsError.message}
            </p>
          ) : null}
          <fieldset data-docs-target="run-agent" tabIndex={-1} className="min-w-0 grid gap-3">
            <legend className="mb-2 text-sm font-semibold text-text">Agent</legend>
            {/* Workbench has no Studio settings editor; admission verifies saved preferences
                against live loaded context, lanes and explicit variant. */}
            <AgentSelector
              agents={picker.agents}
              rows={picker.rows}
              rowErrors={picker.rowErrors}
              unreadable={picker.unreadable}
              targets={target ? [target] : []}
              onTargetsChange={(next) => onTargetChange(next[0] ?? null)}
              isLoading={agentsLoading}
              devUserId={devUserId}
              credentials={credentials}
              endpoints={endpoints}
              maxTargets={1}
              onCredentialListingsChange={onCredentialListingsChange}
              onLoadAgentModels={loadAgentModels}
            />
          </fieldset>
          <fieldset data-docs-target="run-grading" tabIndex={-1} className="min-w-0 grid gap-3">
            <legend className="mb-2 text-sm font-semibold text-text">Grading</legend>
            <JudgeControls
              judgeCredentialId={judgeCredentialId}
              onPickJudgeCredential={onPickJudgeCredential}
              judgeBackend={judgeBackend}
              onPickJudgeBackend={onPickJudgeBackend}
              judgeModel={judgeModel}
              onPickJudgeModel={onPickJudgeModel}
              judgeEffort={judgeEffort}
              onPickJudgeEffort={onPickJudgeEffort}
              judgeChoices={judgeChoices}
              judgeSources={judgeSources}
              judgeCatalogLoading={judgeCatalogLoading}
              judgeCatalogError={judgeCatalogError}
              onRetryJudgeCatalog={onRetryJudgeCatalog}
              judgeCredentialsLoading={judgeCredentialsLoading}
              judgeCredentialsError={judgeCredentialsError}
              onRetryJudgeCredentials={onRetryJudgeCredentials}
            />
          </fieldset>
          <fieldset data-docs-target="run-execution" tabIndex={-1} className="min-w-0 grid gap-3 border-t border-border-soft pt-3">
            <legend className="pr-3 text-sm font-semibold text-text">Execution</legend>
            <label className="grid min-w-0 gap-1 text-xs text-muted">
              run on
              <select
                className="input w-full min-w-0"
                value={sandboxProvider}
                onChange={(event) =>
                  onPickSandbox(event.target.value as SandboxProvider)
                }
              >
                {(lanes.some((lane) => lane.provider === sandboxProvider)
                  ? lanes
                  : [
                      {
                        provider: sandboxProvider,
                        description: sandboxProvider,
                        ready: !lanesUnknown,
                      },
                      ...lanes,
                    ]
                ).map((lane) => (
                  <option key={lane.provider} value={lane.provider} disabled={!lane.ready && !lane.canPrepare && lane.provider !== sandboxProvider}>
                    {lane.ready ? lane.description : lane.canPrepare ? `${lane.description} — prepares automatically` : `${lane.description} — unavailable${lane.reason ? `: ${lane.reason}` : ""}`}
                  </option>
                ))}
              </select>
            </label>
            {selectedLane?.sizesBootDisk && onPickSandboxDiskGb ? (
              <label className="grid min-w-0 gap-1 text-xs text-muted">
                boot disk (GB)
                <input
                  className="input w-full min-w-0"
                  type="number"
                  min={BOOT_DISK_GB.min}
                  max={BOOT_DISK_GB.max}
                  step={10}
                  placeholder="50"
                  value={sandboxDiskGb ?? ""}
                  onChange={(event) => {
                    const next = Number.parseInt(event.target.value, 10);
                    onPickSandboxDiskGb(Number.isNaN(next) ? undefined : next);
                  }}
                />
              </label>
            ) : null}
          </fieldset>
          {unavailableReason ?? selectedLaneReason ?? diskRefusal ?? loadNoticeText ? (
            <p className="font-mono text-[10.5px] text-warn">
              {unavailableReason ?? selectedLaneReason ?? diskRefusal ?? loadNoticeText}
            </p>
          ) : null}
        </div>
      )}
      <Button onClick={onRun} disabled={disabled || selectedLaneBlocked || diskRefusal !== null}>
        ▸ {loadNoticeText ? "Load and run" : "Run"}
      </Button>
    </div>
  );
}
