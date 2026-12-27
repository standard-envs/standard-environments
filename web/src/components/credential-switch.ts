import { useRef, useState } from "react";

import type {
  AgentModelRoute,
  AgentRosterEntry,
  Credential,
  RunTargetSelection,
} from "@/contracts";
import type { CredentialModelListing } from "@/data/client";
import {
  agentForCredential,
  agentOffersByokModel,
  agentOffersNativeModel,
  agentUsesGatewayRoute,
  agentUsesOrderedRoute,
  defaultNativeModel,
  isByokRoute,
  nativeListIsWhole,
} from "@/lib/harness-routing";
import { isSelfHostedAlias } from "@/lib/self-hosted";
import { cardRow, cardRowKey } from "@/lib/harness-versions";
import {
  carryLaunchOptions,
  EFFORT_OPTION,
  freshPickedModel,
  normalizedSelectedFields,
  withFixedLaunchOptions,
} from "@/lib/launch-options";

// A card moves onto another sign-in or own key only from its row read naming it (#1784).

/** True when `credential` can run `agent`, natively or as one of its choices. */
function credentialSupportsAgent(
  credential: Credential,
  agent: AgentRosterEntry,
): boolean {
  return (
    (credential.provider === agent.credentialProvider &&
      agent.credentialKinds.includes(credential.kind)) ||
    Boolean(
      agent.credentialChoices?.some((choice) => choice.credentialId === credential.id),
    )
  );
}

/** Why the cards cannot all move onto `credential`, or undefined when they can. */
export function credentialRouteRefusal(
  credential: Credential,
  targets: readonly RunTargetSelection[],
  agents: readonly AgentRosterEntry[],
): string | undefined {
  if (!credential.usable) {
    return credential.unusableReason ?? "unusable";
  }
  // Which credentials run a harness is the same at every release, so any row of it answers.
  const incompatible = targets.find((target) => {
    const targetAgent = agents.find(
      (candidate) => candidate.name === target.harness,
    );
    return !targetAgent || !credentialSupportsAgent(credential, targetAgent);
  });
  if (incompatible) return `cannot run ${incompatible.harness}`;
  // Picking a credential turns a gateway target native; an ordered run then
  // needs each converted target ordered-capable, as runTargetRefusal requires.
  if (targets.length > 1) {
    const unordered = targets.find((target) => {
      if (target.gateway !== "litellm") return false;
      // A release's live list decides its route, so each card is judged by its own release's row.
      const targetAgent = cardRow(agents, target);
      if (!targetAgent) return true;
      // Review finding shown invalid: an unlisted key is not refused here. This reads the card's
      // release row and the converted target, never the key's own list, and a key with no list
      // leaves the target without a model, which can only make the gateway-smoke branch pass.
      return !agentUsesOrderedRoute(
        targetAgent,
        targetForCredential(targetAgent, target, credential),
      );
    });
    if (unordered) {
      return `ordered runs need live server models (${unordered.harness})`;
    }
  }
  return undefined;
}

/** OpenRouter discovery is platform-wide; native subscription catalogs may be
 * account-scoped, so a different account must explicitly choose its model. */
export function targetForCredential(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  credential: Credential,
): RunTargetSelection {
  const leavingGateway = agentUsesGatewayRoute(
    agent,
    target.providerModelId,
    target.gateway,
  );
  // A model picked under another provider's choice never carries across providers.
  const fromProvider = agentForCredential(
    agent,
    target.gateway ? undefined : target.credentialId,
  ).credentialProvider;
  agent = agentForCredential(agent, credential.id);
  const catalogMatchesCredential =
    credential.id === agent.satisfyingCredentialId ||
    agent.credentialProvider === "openrouter";
  const fromStudio = isSelfHostedAlias(target.providerModelId ?? "");
  const keepCurrentModel =
    !fromStudio &&
    catalogMatchesCredential &&
    fromProvider === agent.credentialProvider &&
    (agentOffersNativeModel(agent, target.providerModelId) ||
      (agent.credentialProvider === "openrouter" && !leavingGateway));
  // A same-provider native pick the key's whole fresh list lacks is kept for runTargetRefusal
  // to name (T14b); a gateway id is no native model, so it takes the list's first (PR 2688 r1).
  const keepForRefusal =
    Boolean(target.providerModelId) &&
    !fromStudio &&
    !target.gateway &&
    fromProvider === agent.credentialProvider &&
    nativeListIsWhole(agent);
  // Review finding declined: this ternary and targetForByokRoute's moved here unchanged from
  // AgentSelector on main (#1784); nested ternaries are this code's idiom and no repo rule bars them.
  const providerModelId = keepCurrentModel
    ? target.providerModelId
    : catalogMatchesCredential
      ? keepForRefusal
        ? target.providerModelId
        : defaultNativeModel(agent)
      : undefined;
  const retainedFields = normalizedSelectedFields(target.selectedFields, keepCurrentModel && Boolean(providerModelId), !fromStudio && target.options?.[EFFORT_OPTION] !== undefined);
  const next: RunTargetSelection = {
    harness: agent.name,
    ...(providerModelId ? { providerModelId } : {}),
    credentialId: credential.id,
    credentialSource: credential.credentialSource,
    ...(keepCurrentModel && target.modelFreshness
      ? { modelFreshness: target.modelFreshness }
      : {}),
    ...(retainedFields ? { selectedFields: retainedFields } : {}),
  };
  return fromStudio ? next : carryLaunchOptions(agent, target, next);
}

/** A BYO gateway route (CheaperInference and kin) picked as a route: the run
 *  goes through the platform gateway funded by that credential. */
export function targetForByokRoute(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  route: AgentModelRoute,
  listing?: CredentialModelListing,
): RunTargetSelection {
  // A gateway pick is kept for runTargetRefusal to name when this key lacks it (T14b); a native
  // id crosses over only when the key's fresh listing (Codex r4), else the roster, offers it.
  const fresh = listing?.freshness === "fresh" ? listing.items : undefined;
  const offered = (id: string | undefined) =>
    id !== undefined &&
    id !== "" &&
    ((target.gateway === "litellm" && !isSelfHostedAlias(id)) ||
      (fresh
        ? fresh.some((model) => model.harborModelName === id && model.available)
        : agentOffersByokModel(agent, id, route.credentialId, { listedOnly: true })));
  const keptModel = offered(target.providerModelId);
  const providerModelId = keptModel
    ? target.providerModelId
    : (fresh
      ? fresh.find((model) => model.available)?.harborModelName
      : route.catalog.models
        ? route.catalog.models.find((model) => model.available)?.providerModelId
        : route.catalog.choices[0]);
  const retainedFields = normalizedSelectedFields(target.selectedFields, keptModel && Boolean(providerModelId), false);
  const built: RunTargetSelection = {
    harness: agent.name,
    ...(providerModelId ? { providerModelId } : {}),
    gateway: "litellm",
    ...(route.credentialId ? { credentialId: route.credentialId } : {}),
    credentialSource: "byo_api_key",
    ...(retainedFields ? { selectedFields: retainedFields } : {}),
  };
  const picked = fresh
    ? fresh.find((model) => model.harborModelName === providerModelId)
    : freshPickedModel(agent, built);
  return withFixedLaunchOptions(agent, built, picked);
}

/** A BYO gateway route with nothing selectable stays listed, disabled with the
 *  reason (SPEC §8.4a), instead of yielding a model-less target (CodeRabbit, PR 379). */
export function byokRouteRefusal(
  route: AgentModelRoute,
  listing?: CredentialModelListing,
): string | undefined {
  // The credential's own listing is the live verdict (ticket 424, Codex r2).
  if (listing?.freshness === "unavailable") {
    return listing.reason ?? "catalog unavailable";
  }
  if (route.catalog.freshness === "unavailable") {
    return route.catalog.reason ?? "catalog unavailable";
  }
  // A key the read left unlisted (no freshness) is listed by picking it (#1784).
  if (!listing && !route.catalog.freshness) return undefined;
  const selectable =
    listing?.freshness === "fresh"
      ? listing.items.some((model) => model.available)
      : route.catalog.models
        ? route.catalog.models.some((model) => model.available)
        : route.catalog.choices.length > 0;
  return selectable ? undefined : "no model available";
}

/** What the switch reads and writes; the selector owns all of it. */
interface CredentialSwitchInputs {
  /** The latest cards, which a switch applies to once its reads land. */
  readonly latest: { readonly current: { readonly targets: readonly RunTargetSelection[] } };
  /** Set once the selector unmounts, so a late read changes nothing. */
  readonly unmounted: { readonly current: boolean };
  readonly credentialListings: ReadonlyMap<string, CredentialModelListing>;
  readonly onLoadAgentModels: (
    name: string,
    credentialId?: string,
    version?: string,
  ) => Promise<AgentRosterEntry>;
  readonly setPickRefusal: (refusal: string | null) => void;
  readonly applyToLatest: (next: readonly RunTargetSelection[], keysChosen?: readonly number[]) => void;
}

/** Moves the cards onto another sign-in, or one card onto an own key's route, each from
 *  its row read naming it; `switchingCredential` is true while those reads run (#1784). */
export function useCredentialSwitch({
  latest,
  unmounted,
  credentialListings,
  onLoadAgentModels,
  setPickRefusal,
  applyToLatest,
}: CredentialSwitchInputs) {
  // Bumped by each credential switch, so only the newest switch changes the cards.
  const credentialSwitchSeq = useRef(0);
  const [switchingCredential, setSwitchingCredential] = useState(false);

  /** Moves every card to `credential` (one per run, runTargetRefusal), each from its row
   *  read naming that sign-in, since the roster loads a list only when a read names it (#1784). */
  async function switchCredential(credential: Credential) {
    const seq = ++credentialSwitchSeq.current;
    setPickRefusal(null);
    setSwitchingCredential(true);
    try {
      // Rows read naming the sign-in, by card row; a card added during the reads is read too.
      const fresh = new Map<string, AgentRosterEntry>();
      /** The cards, keyed by row, whose row this switch has not read yet. */
      const unreadCards = () =>
        new Map(
          latest.current.targets
            .filter((item) => !fresh.has(cardRowKey(item)))
            .map((item) => [cardRowKey(item), item] as const),
        );
      let unread = unreadCards();
      while (unread.size > 0) {
        const read = await Promise.all(
          [...unread.values()].map((item) =>
            onLoadAgentModels(item.harness, credential.id, item.harnessVersion)),
        );
        if (unmounted.current || seq !== credentialSwitchSeq.current) return;
        [...unread.keys()].forEach((key, index) => fresh.set(key, read[index]!));
        unread = unreadCards();
      }
      // If a card added during the reads cannot use this sign-in, no card moves.
      const refusal = credentialRouteRefusal(
        credential, latest.current.targets, [...fresh.values()]);
      if (refusal) {
        setPickRefusal(refusal);
        return;
      }
      // Applied to the cards as they are now, so a card added or changed meanwhile moves too.
      // Review finding shown invalid: a sign-in still being listed is applied at once on purpose.
      // Its cards keep no model until the listings event lands, then targetsOnListedModels gives
      // them the list's first model, so no wait holds the controls meanwhile.
      const cards = latest.current.targets;
      applyToLatest(
        cards.map((item) => {
          const row = fresh.get(cardRowKey(item));
          return row ? targetForCredential(row, item, credential) : item;
        }),
        cards.flatMap((item, at) => (fresh.has(cardRowKey(item)) ? [at] : [])),
      );
    } catch (error) {
      if (seq !== credentialSwitchSeq.current) return;
      setPickRefusal(error instanceof Error ? error.message : String(error));
    } finally {
      if (seq === credentialSwitchSeq.current) setSwitchingCredential(false);
    }
  }

  /** Moves card `index` onto an own key's route from its row read naming that key,
   *  as a sign-in switch does, since a read lists only the keys it names (#1784). */
  async function pickByokRoute(index: number, route: AgentModelRoute) {
    const card = latest.current.targets[index];
    if (!card || !route.credentialId) return;
    const seq = ++credentialSwitchSeq.current;
    setPickRefusal(null);
    setSwitchingCredential(true);
    try {
      let readFor = card;
      let row = await onLoadAgentModels(card.harness, route.credentialId, card.harnessVersion);
      if (unmounted.current || seq !== credentialSwitchSeq.current) return;
      // A release picked during the read changes the card's row, so it is read again at that release.
      for (
        let now = latest.current.targets[index];
        now?.harness === readFor.harness && cardRowKey(now) !== cardRowKey(readFor);
        now = latest.current.targets[index]
      ) {
        readFor = now;
        row = await onLoadAgentModels(now.harness, route.credentialId, now.harnessVersion);
        if (unmounted.current || seq !== credentialSwitchSeq.current) return;
      }
      const listed = row.modelRoutes?.find(
        (candidate) =>
          isByokRoute(candidate) &&
          candidate.credentialId === route.credentialId,
      );
      const listing = credentialListings.get(route.credentialId);
      // The read drops a key whose listing has no model, so the card keeps its current route.
      const refusal = listed && byokRouteRefusal(listed, listing);
      if (!listed || refusal) {
        setPickRefusal(`${card.harness}: ${refusal || "no model available"}`);
        return;
      }
      /** True for the card this read started from, still at its index and on the same row. */
      const moves = (item: RunTargetSelection, itemIndex: number) =>
        itemIndex === index && cardRowKey(item) === cardRowKey(readFor);
      applyToLatest(
        latest.current.targets.map((item, itemIndex) =>
          moves(item, itemIndex) ? targetForByokRoute(row, item, listed, listing) : item,
        ),
        latest.current.targets.flatMap((item, at) => (moves(item, at) ? [at] : [])),
      );
    } catch (error) {
      if (seq !== credentialSwitchSeq.current) return;
      setPickRefusal(error instanceof Error ? error.message : String(error));
    } finally {
      if (seq === credentialSwitchSeq.current) setSwitchingCredential(false);
    }
  }

  return { switchingCredential, switchCredential, pickByokRoute };
}
