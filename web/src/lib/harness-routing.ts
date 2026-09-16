import type {
  AgentCatalogModel,
  AgentModelRoute,
  AgentRosterEntry,
  CatalogUnavailableReason,
  CredentialKind,
  CredentialProvider,
  CredentialSource,
  ModelEndpoint,
  RunTargetSelection,
} from "@/contracts";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { findStudioLoadModel, isSelfHostedAlias } from "@/lib/self-hosted";

/** The provider the platform's own key funds: the retained smoke model is
 *  registered as `openrouter/<id>` (PLATFORM_GATEWAY_PROVIDERS default). */
export const PLATFORM_KEY_PROVIDER: CredentialProvider = "openrouter";

// The server's list of self-hosted aliases is the admission decision; nothing
// here re-derives it from `routing`.

/** The caller's self-hosted catalog is usable while the API still serves it:
 *  a heartbeat-live relay stays runnable for the API's stale window. */
export function selfHostedCatalogFresh(
  agent: AgentRosterEntry | undefined,
): boolean {
  const catalog = agent?.selfHostedModels;
  return Boolean(catalog && catalog.freshness !== "unavailable");
}

export function agentOffersSelfHostedModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
): boolean {
  return Boolean(
    agent &&
    agent.state === "available" &&
    providerModelId &&
    isSelfHostedAlias(providerModelId) &&
    selfHostedCatalogFresh(agent) &&
    agent.selfHostedModels?.choices.includes(providerModelId),
  );
}

/** A Studio model with a chosen target must be loaded before it can run a
 *  trial; the inline load form is how the contributor unblocks this.
 *  `endpoints` undefined means the list has not resolved yet -- distinct
 *  from a resolved empty list -- and blocks any self-hosted target rather
 *  than assuming it needs no load (PR 409 finding 3). */
export function studioLoadRefusal(
  roster: readonly AgentRosterEntry[],
  targets: readonly RunTargetSelection[],
  endpoints: readonly ModelEndpoint[] | undefined,
  activeLoads: ReadonlySet<string> = new Set(),
): string | null {
  const selfHostedTargets = targets.filter((target) => {
    const agent = roster.find((candidate) => candidate.name === target.harness);
    return agentOffersSelfHostedModel(agent, target.providerModelId);
  });
  if (selfHostedTargets.length === 0) return null;
  if (endpoints === undefined) {
    return "Checking self-hosted model state…";
  }
  if (
    selfHostedTargets.some(
      (target) => target.providerModelId != null && activeLoads.has(target.providerModelId),
    )
  ) {
    return "A self-hosted model is reloading; wait for it to finish before launching.";
  }
  const blocked = selfHostedTargets.some((target) => {
    const found = findStudioLoadModel(endpoints, target.providerModelId);
    return Boolean(found) && found?.model.loaded !== true;
  });
  return blocked
    ? "Load the self-hosted model before launching (see its Load button above)."
    : null;
}

export function agentOffersModel(
  agent: AgentRosterEntry,
  providerModelId: string,
  gateway?: "litellm",
  credentialId?: string,
): boolean {
  if (agent.state !== "available") return false;
  if (agentOffersByokModel(agent, providerModelId, credentialId)) return true;
  if (
    agentOffersGatewayModel(agent, providerModelId) &&
    (gateway === "litellm" || !agent?.satisfyingCredentialId)
  )
    return true;
  if (agentUsesGatewayRoute(agent, providerModelId, gateway, credentialId)) return true;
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

/** The agent as one picked credential sees it: that choice's catalog becomes the
 *  native catalog, so every model and route check follows the pick (PR 379). */
export function agentForCredential(
  agent: AgentRosterEntry,
  credentialId: string | undefined,
): AgentRosterEntry {
  const choice = credentialId
    ? agent.credentialChoices?.find((c) => c.credentialId === credentialId)
    : undefined;
  if (!choice) return agent;
  return {
    ...agent,
    modelCatalog: choice.modelCatalog,
    satisfyingCredentialId: choice.credentialId,
    satisfyingCredentialSource: choice.source,
  };
}

export function agentOffersByokModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
  credentialId: string | undefined,
): boolean {
  if (!agent || !providerModelId || !credentialId || agent.state !== "available") {
    return false;
  }
  const route = (agent.modelRoutes ?? []).find(
    (candidate) =>
      candidate.fundingRoute === "byo_api_key" &&
      candidate.credentialId === credentialId &&
      candidate.catalog.freshness !== "unavailable",
  );
  if (!route) return false;
  return route.catalog.models
    ? route.catalog.models.some(
        (model) => model.providerModelId === providerModelId && model.available,
      )
    : route.catalog.choices.includes(providerModelId);
}

export function agentOffersAnyByokModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
): boolean {
  if (!agent || !providerModelId || agent.state !== "available") return false;
  return (agent.modelRoutes ?? []).some((route) => {
    if (
      route.fundingRoute !== "byo_api_key" ||
      route.catalog.freshness === "unavailable"
    ) {
      return false;
    }
    return route.catalog.models
      ? route.catalog.models.some(
          (model) =>
            model.providerModelId === providerModelId && model.available,
        )
      : route.catalog.choices.includes(providerModelId);
  });
}

export function agentOffersGatewayModel(
  agent: AgentRosterEntry | undefined,
  providerModelId: string | undefined,
): boolean {
  if (!agent || !providerModelId || agent.state !== "available") return false;
  const catalog = agent.gatewayModels;
  if (!catalog || catalog.freshness === "unavailable") return false;
  return catalog.models
    ? catalog.models.some(
        (model) => model.providerModelId === providerModelId && model.available,
      )
    : catalog.choices.includes(providerModelId);
}

export function discoverableModels(
  agents: readonly AgentRosterEntry[],
): readonly string[] {
  return modelDiscoveryOptions(agents)
    .filter((model) => model.available)
    .map((model) => model.id);
}

export interface ModelDiscoveryOption {
  readonly id: string;
  readonly available: boolean;
  readonly reason?: string;
  /** Candidate user-funded routes; selection binds one only when exactly one
   *  valid credential offers the model on the selected harness. */
  readonly byokCredentialIds?: readonly string[];
  /** Native credential choices whose scoped catalog offers the model; a sole
   *  match binds the credential, several leave the pick to the caller (PR 379). */
  readonly nativeCredentialIds?: readonly string[];
  /** Self-hosted aliases render under their own group with the server's
   *  display name; provider models keep the id as the label. */
  readonly group?: "self-hosted";
  readonly label?: string;
}

export function modelDiscoveryOptions(
  agents: readonly AgentRosterEntry[],
): readonly ModelDiscoveryOption[] {
  const options = new Map<string, ModelDiscoveryOption>();
  const retain = (
    id: string,
    available: boolean,
    reason?: string,
    extra: Pick<
      ModelDiscoveryOption,
      "group" | "label" | "byokCredentialIds" | "nativeCredentialIds"
    > = {},
  ) => {
    const current = options.get(id);
    const byokCredentialIds = [
      ...new Set([
        ...(current?.byokCredentialIds ?? []),
        ...(extra.byokCredentialIds ?? []),
      ]),
    ];
    const nativeCredentialIds = [
      ...new Set([
        ...(current?.nativeCredentialIds ?? []),
        ...(extra.nativeCredentialIds ?? []),
      ]),
    ];
    const bindings = {
      ...(byokCredentialIds.length > 0 ? { byokCredentialIds } : {}),
      ...(nativeCredentialIds.length > 0 ? { nativeCredentialIds } : {}),
    };
    if (!current || (!current.available && available)) {
      options.set(id, {
        id,
        available,
        ...(reason ? { reason } : {}),
        ...extra,
        ...bindings,
      });
    } else if (byokCredentialIds.length > 0 || nativeCredentialIds.length > 0) {
      options.set(id, { ...current, ...bindings });
    }
  };
  for (const agent of agents) {
    for (const route of agent.modelRoutes ?? []) {
      if (route.fundingRoute !== "byo_api_key") continue;
      for (const model of route.catalog.models ?? []) {
        retain(
          model.providerModelId,
          agent.state === "available" &&
            route.catalog.freshness !== "unavailable" &&
            model.available,
          model.availabilityReason ?? route.catalog.reason ?? agent.reason,
          route.credentialId
            ? { byokCredentialIds: [route.credentialId] }
            : {},
        );
      }
      if (!route.catalog.models) {
        for (const model of route.catalog.choices) {
          retain(
            model,
            agent.state === "available" &&
            route.catalog.freshness !== "unavailable",
            route.catalog.reason,
            {
              ...(route.credentialId
                ? { byokCredentialIds: [route.credentialId] }
                : {}),
            },
          );
        }
      }
    }
    for (const model of agent.gatewayModels?.models ?? []) {
      retain(
        model.providerModelId,
        agent.state === "available" && model.available,
        model.availabilityReason ?? agent.gatewayModels?.reason ?? agent.reason,
      );
    }
    if (!agent.gatewayModels?.models) {
      for (const model of agent.gatewayModels?.choices ?? []) {
        retain(model, agent.state === "available", agent.reason);
      }
    }
    for (const model of agent.selfHostedModels?.models ?? []) {
      retain(model.providerModelId, agent.state === "available", agent.reason, {
        group: "self-hosted",
        label: model.displayName,
      });
    }
    for (const choice of agent.credentialChoices ?? []) {
      const scoped = agentForCredential(agent, choice.credentialId);
      const bind = { nativeCredentialIds: [choice.credentialId] };
      for (const model of choice.modelCatalog.models ?? []) {
        retain(
          model.providerModelId,
          agentOffersModel(scoped, model.providerModelId),
          model.availabilityReason ?? choice.modelCatalog.reason ?? agent.reason,
          bind,
        );
      }
      if (!choice.modelCatalog.models) {
        for (const model of choice.modelCatalog.choices) {
          retain(model, agentOffersModel(scoped, model), agent.reason, bind);
        }
      }
    }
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
    const gatewayModel = gatewayModelId(agent);
    if (gatewayModel)
      retain(gatewayModel, agent.state === "available", agent.reason);
  }
  return [...options.values()].sort((left, right) =>
    left.id.localeCompare(right.id),
  );
}

export function agentUsesOrderedRoute(
  agent?: AgentRosterEntry,
  target?: RunTargetSelection,
): boolean {
  return Boolean(
    agentUsesGatewayRoute(
      agent,
      target?.providerModelId,
      target?.gateway,
      target?.credentialId,
    ) ||
    (agent?.credentialProvider === "openrouter" && agent.modelCatalog.models),
  );
}

export function gatewayModelId(agent?: AgentRosterEntry): string | undefined {
  if (!agent?.routing.gatewaySmokeProven) return undefined;
  const smoke = agent.routing.gatewaySmokeModel;
  const prefix = `${PLATFORM_KEY_PROVIDER}/`;
  return smoke?.startsWith(prefix) ? smoke.slice(prefix.length) : smoke;
}

export function agentUsesGatewayRoute(
  agent?: AgentRosterEntry,
  providerModelId?: string,
  gateway?: "litellm",
  credentialId?: string,
): boolean {
  if (gateway === "litellm" && agentOffersByokModel(agent, providerModelId, credentialId)) {
    return true;
  }
  // A native credential pick scopes the view: with it, a model the gateway
  // also offers stays native unless `gateway` says otherwise (Devin, PR 379 r8).
  if (agent && credentialId && gateway !== "litellm") {
    agent = agentForCredential(agent, credentialId);
  }
  // A self-hosted alias has no credential route to fall back to: picking one
  // is picking the platform gateway, whatever `gateway` says.
  if (agentOffersSelfHostedModel(agent, providerModelId)) return true;
  if (
    agentOffersGatewayModel(agent, providerModelId) &&
    (gateway === "litellm" || !agent?.satisfyingCredentialId)
  )
    return true;
  const model = gatewayModelId(agent);
  return Boolean(
    model &&
    (providerModelId === undefined ||
      (gateway === "litellm" && providerModelId === model)),
  );
}

const SOURCE_KIND: Partial<Record<CredentialSource, CredentialKind>> = {
  byo_oauth: "oauth_subscription",
  byo_api_key: "api_key",
};

/** Derived from roster facts so a new provider or kind needs no web edit. */
export function nativeRouteLabel(agent?: AgentRosterEntry): string {
  if (!agent?.credentialProvider) return "Native credential";
  const provider = providerLabel(agent.credentialProvider);
  const kind =
    SOURCE_KIND[agent.satisfyingCredentialSource ?? "unknown"] ??
    agent.credentialKinds[0];
  return kind ? `${provider} ${KIND_LABEL[kind]}` : `${provider} credential`;
}

/** A gateway row's provider, as the API stamps it from the provider registry;
 *  never parsed from `harborModelName` ("openai/cheaperinference/…" is CheaperInference). */
export function catalogModelProvider(
  model: Pick<AgentCatalogModel, "provider">,
): CredentialProvider | undefined {
  return model.provider || undefined;
}

/** "OpenRouter · platform key": a gateway route named by its provider, never
 *  by the LiteLLM orchestration behind it (principal, 2026-09-16). */
export function platformRouteLabel(
  agent: AgentRosterEntry | undefined,
  providerModelId?: string,
): string {
  const row = agent?.gatewayModels?.models?.find(
    (model) => model.providerModelId === providerModelId,
  );
  if (row) return platformProviderLabel(catalogModelProvider(row));
  const smoke = providerModelId !== undefined && providerModelId === gatewayModelId(agent);
  return platformProviderLabel(smoke ? PLATFORM_KEY_PROVIDER : undefined);
}

/** The platform-key badge for one provider; an unknown provider is not
 *  guessed, the badge just says which key pays. */
export function platformProviderLabel(provider?: CredentialProvider): string {
  return provider ? `${providerLabel(provider)} · platform key` : "Platform key";
}

/** "CheaperInference · main key": a user-funded gateway route by provider
 *  and credential label. */
export function byokRouteLabel(route: AgentModelRoute): string {
  const provider = route.provider ? providerLabel(route.provider) : "BYO key";
  return route.credentialLabel ? `${provider} · ${route.credentialLabel}` : provider;
}

function routingLabel(
  classification: AgentRosterEntry["routing"]["classification"],
): string {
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
  const selfHosted = agent.routing.selfHostedSmokeProven
    ? "; self-hosted proven"
    : "";
  const providers = agent.routing.acceptedProviders.length
    ? `source accepts ${agent.routing.acceptedProviders.join(", ")}; ${smoke}${selfHosted}`
    : `${agent.credentialProvider ?? "no proven provider"}${selfHosted}`;
  const route = routingLabel(agent.routing.classification);
  const mechanism = mechanismLabel(agent.routing.routingMechanism);
  const evidence =
    agent.routing.evidenceFreshness === "fresh"
      ? ""
      : agent.routing.evidenceFreshness === "stale"
        ? ` · stale evidence${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`
        : ` · evidence unavailable${agent.routing.evidenceError ? `: ${agent.routing.evidenceError}` : ""}`;
  const blocker = agent.routing.gatewayBlocker
    ? ` · gateway blocked: ${agent.routing.gatewayBlocker}`
    : "";
  return `${agent.name} — ${providers} · ${route}${mechanism ? ` · ${mechanism}` : ""}${blocker}${evidence}${reason ? ` — ${reason}` : ""}`;
}

/** Friendly labels for catalog refusal reasons (ticket 191). */
const CATALOG_UNAVAILABLE_REASON_LABEL: Record<CatalogUnavailableReason, string> = {
  credential_unusable: "Add an API key to enumerate models.",
  harbor_unavailable: "Harbor is unavailable.",
  provider_timeout: "The provider timed out.",
  provider_rate_limited: "The provider is rate-limited; try again shortly.",
  provider_unavailable: "The provider is unavailable.",
  invalid_response: "The provider returned an unreadable response.",
  response_too_large: "The provider's response was too large to read.",
  connector_replaced: "The relay connection changed mid-fetch.",
  cache_expired: "The cached catalog expired before it could refresh.",
  platform_key_missing: "The operator has not added an API key; models cannot be enumerated.",
  platform_key_unusable:
    "The provider rejected the operator's enumeration key; only the operator can fix this.",
};

/** `provider` names the provider in operator-key refusal messages. */
export function catalogUnavailableReasonLabel(
  reason: CatalogUnavailableReason | string | undefined,
  provider?: CredentialProvider,
): string | undefined {
  if (!reason) return undefined;
  if (reason === "platform_key_missing" && provider) {
    return `The operator has not added an API key for ${providerLabel(provider)}; models cannot be enumerated.`;
  }
  if (reason === "platform_key_unusable" && provider) {
    return `${providerLabel(provider)} rejected the operator's enumeration key; only the operator can fix this.`;
  }
  if (!Object.hasOwn(CATALOG_UNAVAILABLE_REASON_LABEL, reason)) return undefined;
  return CATALOG_UNAVAILABLE_REASON_LABEL[reason as CatalogUnavailableReason];
}
