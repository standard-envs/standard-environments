"use client";

import Link from "next/link";
import { useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";

import type {
  AgentCatalogModel,
  AgentRosterEntry,
  AgentVerdict,
  Credential,
  ModelEndpoint,
  EndpointModel,
  RunTargetSelection,
  StudioLoadRequest,
  StudioLoadStatus,
  UnreadableAgent,
} from "@/contracts";
import {
  gatewayPickNotOffered,
  nativeListIsWhole,
  ownKeyRouteLacksModel,
  ownKeyRouteUnread,
  agentOffersGatewayModel,
  agentOffersModel,
  agentOffersSelfHostedModel,
  agentUsesGatewayRoute,
  agentUsesOrderedRoute,
  catalogUnavailableReasonLabel,
  gatewayModelId,
  harnessOptionLabel,
  nativeRouteLabel,
  rosterWithListings,
  selfHostedCatalogFresh,
  agentForCredential,
  credentialChoicesCap,
  defaultNativeModel,
  firstSelectableNativeModel,
  byokRouteLabel,
  isByokRoute,
  keysBesideSignIn,
  nativeListIsFresh,
  OWNER_KEYS_PROVIDER,
  ownerKeysProviderLabel,
  ownerKeysRouteLabel,
  rosterObservedAt,
  rosterReadAfter,
  needsKeyPick,
  withSatisfyingCredential,
} from "@/lib/harness-routing";
import {
  byokRouteRefusal,
  credentialRouteRefusal,
  targetForByokRoute,
  targetForCredential,
  useCredentialSwitch,
} from "@/components/credential-switch";
import { LaunchOptionControls } from "@/components/launch-option-controls";
import {
  DIRECT_SOURCE,
  OpenRouterModelCombobox,
  type LoadCredentialModels,
} from "@/components/openrouter-model-combobox";
import { AgentDropdown } from "@/components/agent-dropdown";
import {
  ApiRequestError,
  fetchCredentialModels,
  nextPickerReadSequence,
  type CredentialModelListing,
} from "@/data/client";
import { ModelSamplingForm } from "@/components/model-sampling-form";
import { StudioLoadForm } from "@/components/studio-load-form";
import { useIdentity } from "@/lib/identity";
import { liveSubject, readUntil, useLiveEvents } from "@/lib/live-events";
import { useStudioModelBindings } from "@/lib/use-studio-model-bindings";
import { cn } from "@/lib/utils";
import type { StudioSettingsModel } from "@/lib/use-model-settings";
import { ModelSettingsForm } from "@/components/model-settings-form";
import type { SettingsSave } from "@/components/model-sampling-form";
import { HarnessVersionPicker } from "@/components/harness-version-picker";
import {
  cardRow,
  cardRowKey,
  carryHarnessVersions,
  catalogIsListing,
  LISTING_DEADLINE_MS,
  listedCredential,
  listingStalledMessage,
  MAX_COMPARED_VERSIONS,
  resolvedHarnessVersion,
  rowCredentials,
  rowKeyOf,
  rowNamed,
  withHarnessVersion,
} from "@/lib/harness-versions";
import {
  carryLaunchOptions,
  endpointPick,
  freshPickedModel,
  offersCompaction,
  pickedCatalogModel,
  withCompaction,
  withFixedLaunchOptions,
} from "@/lib/launch-options";
import { KIND_LABEL, providerLabel } from "@/lib/credential-catalog";
import { liveModelFromOption, type OpenRouterModelOption } from "@/lib/model-search";
import { modelTokenPriceLabel } from "@/lib/model-pricing";
import {
  findSelfHostedModel,
  isSelfHostedAlias,
  probeReasonLabel,
  selfHostedSource,
  serverKindLabel,
  type SelfHostedSource,
} from "@/lib/self-hosted";

function firstSelfHostedModel(agent: AgentRosterEntry): string | undefined {
  if (!selfHostedCatalogFresh(agent)) return undefined;
  return agent.selfHostedModels?.models?.find((model) => model.available)
    ?.providerModelId;
}

/** The first route a fresh pick can run: native, then self-hosted, then the
 *  platform gateway, then the caller's own keys (Codex, PR 421 r1). */
function firstSelectableRoute(
  agent: AgentRosterEntry,
): { providerModelId: string; gateway?: "litellm"; credentialId?: string } | undefined {
  const native = firstSelectableNativeModel(agent) ?? firstSelfHostedModel(agent);
  if (native) return { providerModelId: native };
  const gateway = agent.gatewayModels;
  if (gateway && gateway.freshness !== "unavailable") {
    const id = gateway.models
      ? gateway.models.find((model) => model.available)?.providerModelId
      : gateway.choices[0];
    if (id) return { providerModelId: id, gateway: "litellm" };
  }
  for (const route of agent.modelRoutes ?? []) {
    if (!isByokRoute(route)) continue;
    if (route.catalog.freshness === "unavailable") continue;
    const id = route.catalog.models
      ? route.catalog.models.find((model) => model.available)?.harborModelName
      : route.catalog.choices[0];
    if (id) return { providerModelId: id, gateway: "litellm", credentialId: route.credentialId };
  }
  return undefined;
}

function firstSelectableModel(agent: AgentRosterEntry): string | undefined {
  return firstSelectableRoute(agent)?.providerModelId;
}

/** What a fresh card starts on by itself, never the owner's key: its own sign-in or key, else the
 *  one own-key route or server there is, else the key marked default. A card that asks has none. */
function defaultRoute(
  agent: AgentRosterEntry,
  credentials?: readonly Credential[],
  endpoints?: readonly ModelEndpoint[],
): ReturnType<typeof firstSelectableRoute> {
  if (agent.credentialChoiceRequired) return undefined;
  const native = defaultNativeModel(agent);
  if (native) return { providerModelId: native };
  if (agent.satisfyingCredentialId) return undefined;
  const keys = (agent.modelRoutes ?? []).filter(
    (route) => isByokRoute(route) && !byokRouteRefusal(route),
  );
  const served = firstSelfHostedModel(agent);
  const servers = served ? uniqueSelfHostedSources(agent, endpoints).length : 0;
  // Review finding declined (PR 4760): a CLI picked before the sign-ins are read asks, which is safe.
  // Only a person's pick makes an empty card; no page adds one of its own, so none is filled later.
  const marked = keys.filter((route) =>
    credentials?.some((credential) => credential.id === route.credentialId && credential.isDefault),
  );
  // Until the server list is read its servers cannot be counted, so nothing is the only one.
  const only = (!served || endpoints !== undefined) && keys.length + servers === 1;
  const route = marked.length === 1 ? marked[0] : only ? keys[0] : undefined;
  if (!route) return only && served ? { providerModelId: served } : undefined;
  const id = route.catalog.models
    ? route.catalog.models.find((model) => model.available)?.harborModelName
    : route.catalog.choices[0];
  return id ? { providerModelId: id, gateway: "litellm", credentialId: route.credentialId } : undefined;
}

/** A card with no model takes a fresh stored list's default (PR 2688 r4), keeping absent picks
 *  for refusal (T14b); fresh rows also fill an unset sole required effort encoded by the ID. */
function targetsOnListedModels(
  targets: readonly RunTargetSelection[],
  rows: ReadonlyMap<string, AgentRosterEntry>,
): readonly RunTargetSelection[] {
  let changed = false;
  const next = targets.map((target) => {
    const row = rows.get(cardRowKey(target));
    if (!row) return target;
    const gatewayRouted = Boolean(target.gateway);
    const agent = agentForCredential(row, gatewayRouted ? undefined : target.credentialId);
    let candidate = target;
    // Review finding declined: a held pick that another release's list lacks is neither swapped nor
    // refused, because that list proves no absence at this release (ticket 169 §2, PR 2688 r1).
    if (!gatewayRouted && !target.providerModelId) {
      if (!nativeListIsFresh(agent)) return target;
      const fallback = firstSelectableNativeModel(agent);
      if (!fallback) return target;
      candidate = { ...target, providerModelId: fallback };
    }
    const resolved = withFixedLaunchOptions(agent, candidate, freshPickedModel(agent, candidate));
    if (resolved !== target) {
      changed = true;
      return resolved;
    }
    return target;
  });
  return changed ? next : targets;
}

/** An available harness's target. Version-first mode allows the card to choose
 *  a release before it has a model to select. */
function targetFor(
  agent: AgentRosterEntry,
  preferredModel?: string,
  gateway?: "litellm",
  credentialId?: string,
  pickVersionFirst = false,
  credentials?: readonly Credential[],
  endpoints?: readonly ModelEndpoint[],
): RunTargetSelection | null {
  if (agent.state !== "available") return null;
  const preferred =
    preferredModel && agentOffersModel(agent, preferredModel, gateway, credentialId);
  const fallback = preferred ? undefined : defaultRoute(agent, credentials, endpoints);
  const providerModelId = preferred ? preferredModel : fallback?.providerModelId;
  // A list with models and no default still makes a card, with no model on it.
  if (agent.modelCatalog.models && !providerModelId && !pickVersionFirst && !keysBesideSignIn(agent) &&
    !firstSelectableModel(agent)) return null;
  gateway = gateway ?? fallback?.gateway;
  credentialId = credentialId ?? fallback?.credentialId;
  const gatewayRouted = agentUsesGatewayRoute(
    agent,
    providerModelId,
    gateway,
    credentialId,
  );
  const built: RunTargetSelection = {
    harness: agent.name,
    ...(providerModelId ? { providerModelId } : {}),
    ...(gatewayRouted ? { gateway: "litellm" as const } : {}),
    ...(gatewayRouted && credentialId ? { credentialId } : {}),
    ...(gatewayRouted && credentialId
      ? { credentialSource: "byo_api_key" as const }
      : {}),
    ...(!gatewayRouted && agent.satisfyingCredentialId
      ? { credentialId: agent.satisfyingCredentialId }
      : {}),
    ...(!gatewayRouted && agent.satisfyingCredentialSource
      ? { credentialSource: agent.satisfyingCredentialSource }
      : {}),
  };
  const modelAgent = agentForCredential(agent, gatewayRouted ? undefined : built.credentialId);
  return withFixedLaunchOptions(modelAgent, built, freshPickedModel(modelAgent, built));
}

/** The card with no login named. */
function withoutLogin(target: RunTargetSelection): RunTargetSelection {
  return { ...target, credentialId: undefined, credentialSource: undefined };
}

const NO_ROW_ERRORS: ReadonlyMap<string, Error> = new Map();
const NO_UNREADABLE: readonly UnreadableAgent[] = [];
const NO_LISTINGS: ReadonlyMap<string, CredentialModelListing> = new Map();

function selectionUsesOrderedRoute(
  targets: readonly RunTargetSelection[],
  agents: readonly AgentRosterEntry[],
): boolean {
  return targets.every((target) =>
    agentUsesOrderedRoute(
      cardRow(agents, target),
      target,
    ),
  );
}

/** True while the main VM is still making `key`'s list on `row`. A row's own catalog is the default
 *  sign-in's list; each key's list is in its credential choice (#1784). */
function listingFor(row: AgentRosterEntry, key: string | undefined): boolean {
  return catalogIsListing(agentForCredential(row, key));
}

/** A usable sign-in whose default model read needs a release to list. */
function needsExactRelease(row: AgentRosterEntry): boolean {
  return row.harnessVersions?.versions.length === 0 && Boolean(row.satisfyingCredentialId) &&
    row.modelCatalog.userListed === true && row.modelCatalog.reason === "listing_unsupported";
}

/** An option's refusal from its verdict; the model checks need its full row,
 *  so an unpicked option defers them to the pick. */
function harnessReason(
  agent: AgentVerdict,
  row: AgentRosterEntry | undefined,
  targets: readonly RunTargetSelection[],
  targetRows: readonly AgentRosterEntry[],
  credentials?: readonly Credential[],
  pickHarnessVersions = false,
): string | undefined {
  if (agent.name === "nop" || agent.name === "oracle") {
    // Gate probes run through the task's gate button, never as a chosen
    // harness (ticket 135).
    return "gate probe — use Run gate on the task";
  }
  if (agent.state !== "available") {
    const failed = row?.modelRoutes?.filter(
      (route) => isByokRoute(route) && route.catalog.freshness === "unavailable",
    ) ?? [];
    if (failed.length) {
      return failed.map((route) =>
        `${byokRouteLabel(route)}: ${catalogUnavailableReasonLabel(route.catalog.reason, route.provider) ?? "catalog unavailable"}`,
      ).join("; ");
    }
    return agent.reason;
  }
  const own = targets.filter((target) => target.harness === agent.name);
  const cards = own.length;
  if (cards > 0) {
    if (!pickHarnessVersions || !row?.harnessVersions || cards >= MAX_COMPARED_VERSIONS) {
      return "already selected";
    }
    // A kept pick outside the live list also counts when adding a comparison card.
    const listed = row.harnessVersions.versions;
    if (listed.length === 0) {
      // A successful exact read is enough to open another card for a recorded release.
      return own.some((target) => target.harnessVersion && cardRow(targetRows, target))
        ? undefined
        : "already selected";
    }
    const releases = new Set([...listed, ...own.flatMap((target) => target.harnessVersion ?? [])]);
    return cards < releases.size ? undefined : "already selected";
  }
  if (!row) return undefined;
  const credentialId = targets[0]?.credentialId;
  // Same rule as runTargetRefusal: only a proven ordered route can join.
  const routed = agentUsesOrderedRoute;
  const selectedAgents = targets.map((target) =>
    cardRow(targetRows, target),
  );
  const selectedUsesGateway = selectedAgents.some((candidate, index) =>
    agentUsesGatewayRoute(
      candidate,
      targets[index]?.providerModelId,
      targets[index]?.gateway,
      targets[index]?.credentialId,
    ),
  );
  if (
    targets.length > 0 &&
    selectedUsesGateway !==
      agentUsesGatewayRoute(
        row,
        targets[0]?.providerModelId,
        targets[0]?.gateway,
        targets[0]?.credentialId,
      )
  ) {
    return "different routing path";
  }
  if (
    selectedUsesGateway &&
    targets[0]?.providerModelId &&
    !agentOffersModel(
      row,
      targets[0].providerModelId,
      "litellm",
      targets[0].credentialId,
    )
  ) {
    return `${row.name} does not offer ${targets[0].providerModelId}.`;
  }
  const selectionIsOrdered = selectionUsesOrderedRoute(targets, targetRows);
  if (targets.length > 0 && (!selectionIsOrdered || !routed(row))) {
    /* Not disabled: choosing it REPLACES the current selection (see
       addHarness). Refusing here stranded the contributor whenever the
       default target used a static catalog — every other agent went grey
       with no way forward but discovering the tiny remove link. */
    return undefined;
  }
  if (
    !selectedUsesGateway &&
    credentialId &&
    !selectedUsesGateway &&
    (credentials && routeCredentials(row, credentials).length > 0
      ? !routeCredentials(row, credentials).some(
          (credential) =>
            credential.id === credentialId &&
            credential.usable,
        )
      : Boolean(
          row.satisfyingCredentialId &&
            row.satisfyingCredentialId !== credentialId,
        ))
  ) {
    return "different satisfying credential";
  }
  // Saved keys beside a sign-in keep its card when it lists no model, so a key can be picked (STA-1482).
  const cardWithoutModel = keysBesideSignIn(row) || (pickHarnessVersions && needsExactRelease(row));
  if (row.modelCatalog.models && !firstSelectableModel(row) && !cardWithoutModel) {
    return (
      catalogUnavailableReasonLabel(
        row.modelCatalog.reason,
        row.credentialProvider,
      ) ?? "no fresh available model"
    );
  }
  return undefined;
}

/** A null price means the subscription pays, unless the launch credential is a
 * metered API key (191: direct-key catalogs publish no price). */
function unpricedLabel(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
): string {
  const source = target.credentialSource ?? agent.satisfyingCredentialSource;
  return source === "byo_api_key" ? "metered by the provider" : "subscription";
}

/** Show only capabilities reported for this model. */
function ModelCapabilities({ model }: { model: AgentCatalogModel }) {
  const details = [
    model.contextLength ? `${model.contextLength.toLocaleString()} context` : "",
    [model.inputModalities.join(", "), model.outputModalities.join(", ")].filter(Boolean).join(" → "),
    model.supportedParameters.join(", "),
  ].filter(Boolean);
  return details.length ? (
    <details className="font-mono text-[10px] text-faint">
      <summary className="cursor-pointer">Model capabilities</summary>
      <span>{details.join(" · ")}</span>
    </details>
  ) : null;
}

/** A model's name, tier and price; with no login picked, nothing is known about who bills it. */
function modelLabel(
  model: AgentCatalogModel,
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  unpicked = false,
): string {
  const tier = model.isFree ? "Free" : "Paid";
  const price = model.price
    ? modelTokenPriceLabel(model.price)
    : unpicked ? "" : unpricedLabel(agent, target);
  const unavailableReason = modelUnavailableReason(model, agent);
  const reason = model.available
    ? ""
    : ` — ${unavailableReason ?? "unavailable"}`;
  return `${model.displayName} (${model.providerModelId}) — ${tier}${price && ` · ${price}`}${reason}`;
}

function modelUnavailableReason(
  model: AgentCatalogModel,
  agent: AgentRosterEntry,
): string | undefined {
  return (
    catalogUnavailableReasonLabel(
      model.availabilityReason,
      agent.credentialProvider,
    ) ?? model.availabilityReason
  );
}

/** One route entry per self-hosted server behind the agent's aliases. */
function uniqueSelfHostedSources(
  agent: AgentRosterEntry,
  endpoints: readonly ModelEndpoint[] | undefined,
): SelfHostedSource[] {
  const out: SelfHostedSource[] = [];
  for (const model of agent.selfHostedModels?.models ?? []) {
    const found = selfHostedSource(endpoints, model.providerModelId);
    if (!out.some((known) => known.key === found.key)) out.push(found);
  }
  // Editable labels can collide; the endpoint id tail keeps two servers apart
  // (Codex P2, PR 413 r4), as the picker headings already do.
  const uses = new Map<string, number>();
  for (const source of out) uses.set(source.label, (uses.get(source.label) ?? 0) + 1);
  return out.map((source) =>
    (uses.get(source.label) ?? 0) > 1
      ? { ...source, label: `${source.label} · ${source.key.split(":").at(-1)?.slice(0, 8) ?? ""}` }
      : source,
  );
}

/** The caller's self-hosted models this harness may run, grouped. */
function SelfHostedOptions({
  agent,
  endpoints,
  sourceKey,
}: {
  agent: AgentRosterEntry;
  endpoints?: readonly ModelEndpoint[];
  /** Only this server's aliases (Codex P2, PR 413 r8). */
  sourceKey?: string;
}) {
  const models = (agent.selfHostedModels?.models ?? []).filter(
    (model) =>
      sourceKey === undefined ||
      selfHostedSource(endpoints, model.providerModelId).key === sourceKey,
  );
  if (models.length === 0) return null;
  const fresh = selfHostedCatalogFresh(agent);
  const reason = agent.selfHostedModels?.reason;
  return (
    <optgroup label="Self-hosted servers">
      {models.map((model) => {
        const refusal = fresh ? model.availabilityReason : reason;
        const refusalLabel = refusal ? probeReasonLabel(refusal) : undefined;
        return (
          <option
            key={model.providerModelId}
            value={model.providerModelId}
            disabled={!fresh || !model.available}
            title={refusalLabel}
          >
            {model.displayName} ({model.providerModelId})
            {!fresh || !model.available
              ? ` — ${refusalLabel ?? "unavailable"}`
              : ""}
          </option>
        );
      })}
    </optgroup>
  );
}

function targetForModel(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  providerModelId: string,
): RunTargetSelection {
  const gatewayModel = gatewayModelId(agent);
  const nativeOffers = agent.modelCatalog.models
    ? agent.modelCatalog.models.some(
        (model) => model.providerModelId === providerModelId && model.available,
      )
    : agent.modelCatalog.choices.includes(providerModelId);
  const gatewayRouted =
    agentOffersSelfHostedModel(agent, providerModelId) ||
    (agentOffersGatewayModel(agent, providerModelId) &&
      (!nativeOffers || target.gateway === "litellm")) ||
    (gatewayModel === providerModelId &&
      (!nativeOffers || target.gateway === "litellm"));
  return carryLaunchOptions(agent, target, {
    harness: agent.name,
    providerModelId,
    ...(gatewayRouted ? { gateway: "litellm" as const } : {}),
    ...nativeCredential(agent, target, gatewayRouted),
  });
}

/** A native target keeps the credential the contributor chose across model
 *  changes; only a fresh target starts from the server's preferred one. */
function nativeCredential(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  gatewayRouted: boolean,
): Pick<RunTargetSelection, "credentialId" | "credentialSource"> {
  if (gatewayRouted) return {};
  const filled = withSatisfyingCredential(agent, target);
  return {
    ...(filled.credentialId ? { credentialId: filled.credentialId } : {}),
    ...(filled.credentialSource ? { credentialSource: filled.credentialSource } : {}),
  };
}

/** The combobox's own routes are the source of truth (ticket 169 §2): a
 *  live-only pick still builds a valid target without re-deriving membership. */
function targetForSelectedOption(
  agent: AgentRosterEntry,
  target: RunTargetSelection,
  option: OpenRouterModelOption,
): RunTargetSelection {
  const providerModelId = option.providerModelId;
  const gatewayModel = gatewayModelId(agent);
  const hasDirect = option.routes.includes("direct");
  const hasOwnerKeys = option.routes.includes("owner_keys");
  const gatewayRouted =
    agentOffersSelfHostedModel(agent, providerModelId) ||
    (hasOwnerKeys && (!hasDirect || target.gateway === "litellm")) ||
    (gatewayModel === providerModelId && (!hasDirect || target.gateway === "litellm"));
  return carryLaunchOptions(agent, target, {
    harness: agent.name,
    providerModelId,
    ...(option.credentialId
      ? {
          gateway: "litellm" as const,
          credentialId: option.credentialId,
          credentialSource: "byo_api_key" as const,
        }
      : {}),
    ...(!option.credentialId && gatewayRouted
      ? { gateway: "litellm" as const }
      : {}),
    ...(!option.credentialId
      ? nativeCredential(agent, target, gatewayRouted)
      : {}),
    ...(option.sourceFreshness ? { modelFreshness: option.sourceFreshness } : {}),
    ...(gatewayRouted && option.efforts !== undefined
      ? { gatewayCatalogModel: liveModelFromOption(option) } : {}),
  });
}

/** Every vault credential of the agent's provider and kinds; unusable rows
 *  stay listed, disabled with their reason (SPEC §8.4a). */
function routeCredentials(
  agent: AgentRosterEntry,
  credentials: readonly Credential[] | undefined,
): readonly Credential[] {
  if (!credentials) return [];
  // A usable credential the roster left off its capped choices has no
  // credential-scoped catalog yet, so it is not selectable (Devin, PR 379 r5).
  const offered = new Set(
    (agent.credentialChoices ?? []).map((choice) => choice.credentialId),
  );
  return credentials.filter(
    (credential) =>
      offered.has(credential.id) ||
      (credential.provider === agent.credentialProvider &&
        agent.credentialKinds.includes(credential.kind) &&
        (!credential.usable || !credentialChoicesCap(agent, credential.provider))),
  );
}

//: A failed HTTP read retries after this delay when no Retry-After is supplied.
const LISTING_RETRY_MS = 15_000;
/** A rejected read may retry; stored listings wait for an event or roster read. */
interface ListingRecord {
  readonly listing?: CredentialModelListing;
  readonly loadedAt: number;
  /** Page-local recovery marker that asks once for the complete live list. */
  readonly rosterRecovered?: true;
  /** Refresh a full live list while keeping it visible. */
  readonly refreshAfterRoster?: true;
  /** The API's `Retry-After` on a refused request; the window otherwise. */
  readonly retryAfterMs?: number;
}

function retryAfterOf(error: unknown): number | undefined {
  return error instanceof ApiRequestError ? error.retryAfterMs : undefined;
}

/** A fresh record past its expiry reads as stale until the refresh lands. */
function publishedListing(record: ListingRecord, now: number): CredentialModelListing {
  const listing = record.listing as CredentialModelListing;
  if (listing.freshness !== "fresh") return listing;
  const expiresAt = listingExpiresAt(record);
  if (expiresAt === undefined || expiresAt > now) return listing;
  return { ...listing, freshness: "stale", reason: "cache_expired" };
}

function listingExpiresAt(record: ListingRecord): number | undefined {
  if (record.rosterRecovered) return undefined;
  const { listing, loadedAt } = record;
  const window = loadedAt + (record.retryAfterMs ?? LISTING_RETRY_MS);
  if (!listing) return window;
  if (listing.freshness !== "fresh" || listing.liveAccountCatalog === false) return undefined;
  const deadline = listing.freshUntil ? Date.parse(listing.freshUntil) : Number.NaN;
  return deadline > loadedAt ? deadline : undefined;
}

/** A locked target keeps its options: its fieldset blocks input, and this drops a default's effect. */
function onLockedOption(): void {}

function credentialRouteLabel(credential: Credential): string {
  return `${credential.label} — ${providerLabel(credential.provider)} ${KIND_LABEL[credential.kind]}`;
}

/** Pick harness, route, model and launch options for the selected run targets. */
export function AgentSelector({
  agents,
  targets,
  onTargetsChange: emitTargets,
  isLoading = false,
  devUserId,
  credentials,
  removedCredential,
  endpoints,
  maxTargets,
  loadCredentialModels,
  onCredentialListingsChange,
  onHarnessLoading,
  onLoadStudioModel,
  onUnloadStudioModel,
  onLoadStudioProgress,
  onStudioLoadSettled,
  onStudioLoadActive,
  onSetModelSampling,
  onModelSamplingPending,
  onModelSettingsReady,
  pickHarnessVersions = false,
  harnessVersionError,
  ownRoutesOnly = false,
  offerCompaction = true,
  onDemandReads = false,
  storedListings = NO_LISTINGS,
  targetLocked = false,
  unpickedLogin,
  suggested = false,
  onLoadAgentModels: loadAgentModels,
  heldAgentModels,
  rows,
  rowErrors = NO_ROW_ERRORS,
  versionFallbackRows,
  unreadable = NO_UNREADABLE,
  dropdown = false,
}: {
  /** One searchable drop-down for the route and model; for a single pick only. */
  dropdown?: boolean;
  /** Every agent's verdict: the options. */
  agents: readonly AgentVerdict[];
  /** Full rows of the picked agents (`usePickerRoster`): cards and model checks. */
  rows: ReadonlyMap<string, AgentRosterEntry>;
  /** Picked agents whose full read failed. */
  rowErrors?: ReadonlyMap<string, Error>;
  /** Unversioned display rows for cards whose exact release was refused. */
  versionFallbackRows?: ReadonlyMap<string, AgentRosterEntry>;
  /** List rows this bundle could not read; shown disabled. */
  unreadable?: readonly UnreadableAgent[];
  targets: readonly RunTargetSelection[];
  /** `keysChosen` lists the cards a sign-in or own-key switch moved, whose keys the user picked. */
  onTargetsChange: (targets: readonly RunTargetSelection[], keysChosen?: readonly number[]) => void;
  isLoading?: boolean;
  /** Enables the OpenRouter model picker's live search (ticket 169). */
  devUserId?: string;
  /** Caps ordered targets; omit for the unlimited multi-harness launcher. */
  maxTargets?: number;
  /** The vault's credentials: a native route with several usable ones is a choice. */
  credentials?: readonly Credential[];
  /** A removed sign-in a saved pick still names, so the drop-down's button can say which. */
  removedCredential?: Credential;
  /** The vault's self-hosted servers; only present model rows carrying a
   *  non-null `loadOptions` render the inline Studio load form. */
  endpoints?: readonly ModelEndpoint[];
  /** Overrides the per-credential listing transport (ticket 424); tests
   *  inject a controlled fake here. */
  loadCredentialModels?: LoadCredentialModels;
  /** Mirrors the fetched listings to the launch gate (`credentialListingRefusal`). */
  onCredentialListingsChange?: (
    listings: ReadonlyMap<string, CredentialModelListing>,
  ) => void;
  /** Whether a picked harness is still being read, while `targets` hold the one before it. */
  onHarnessLoading?: (loading: boolean) => void;
  onLoadStudioModel?: (
    endpointId: string,
    gatewayAlias: string,
    request: StudioLoadRequest,
  ) => Promise<StudioLoadStatus | undefined>;
  onUnloadStudioModel?: (endpointId: string, gatewayAlias: string) => Promise<void>;
  onLoadStudioProgress?: (
    endpointId: string,
    gatewayAlias: string,
  ) => Promise<StudioLoadStatus | undefined>;
  /** Re-reads endpoint state after a load settles; wired to endpoints.refresh. */
  onStudioLoadSettled?: (endpointId: string, model: EndpointModel) => Promise<void> | void;
  /** Mirrors a Studio form's in-flight load per alias, for the launch gate. */
  onStudioLoadActive?: (gatewayAlias: string, active: boolean) => void;
  /** Saves a self-hosted model's sampling for the runs about to launch. */
  onSetModelSampling?: (
    endpointId: string,
    gatewayAlias: string,
    sampling: Readonly<Record<string, number | string | null>>,
  ) => Promise<void>;
  /** Mirrors one sampling form's unsaved or in-flight edits to the launch gate. */
  onModelSettingsReady?: (model: StudioSettingsModel, save: SettingsSave | null) => void;
  onModelSamplingPending?: (
    gatewayAlias: string,
    pending: boolean,
    formId: string,
  ) => void;
  /** Version picker and same-CLI A/B; only the benchmark launcher forwards picks. */
  pickHarnessVersions?: boolean;
  /** Launch refusal associated with the attempted pin on one card. */
  harnessVersionError?: { index: number; message: string };
  /** A campaign launch or a plugin pick: the caller's own routes only, each with why it
   *  cannot be used; the platform key's routes are neither offered nor counted. */
  ownRoutesOnly?: boolean;
  /** False where the pick never reaches a compacting launch, such as a team seat. */
  offerCompaction?: boolean;
  /** A plugin pick: only the selected keys are listed on open, and the model search waits for the viewer. */
  onDemandReads?: boolean;
  /** Listings the rows carry whole (`storedListings`, STA-872): used as read ones, never read. */
  storedListings?: ReadonlyMap<string, CredentialModelListing>;
  /** A join: the card stays as its host seeded it, and only the route can change. */
  targetLocked?: boolean;
  /** Names the route of a card with no login picked, which then takes none by itself: a start.sh
   *  agent runs on its package's own login until the person picks one. */
  unpickedLogin?: string;
  /** The one card shows what runs while nothing is picked, so it is not filled in, judged or removed. */
  suggested?: boolean;
  /** Reads a picked agent in full at `version`, with the list of the sign-in it names; a
   *  target is added or moved from the row this resolves with. */
  onLoadAgentModels: (
    name: string,
    credentialId?: string,
    version?: string,
  ) => Promise<AgentRosterEntry>;
  /** The row that read would bring, when the page holds it and nothing has changed since
   *  (`usePickerRoster`); a pick it answers shows at once. */
  heldAgentModels?: (
    name: string,
    credentialId?: string,
    vault?: readonly Credential[],
  ) => AgentRosterEntry | undefined;
}) {
  const live = useLiveEvents();
  const { identity, capabilities } = useIdentity();
  const viewerId = devUserId ?? identity.userId;
  const studioModels = useStudioModelBindings(endpoints, targets.map((target) => target.providerModelId), viewerId);
  // Route and model controls rebuild targets; each card keeps its version pick.
  const emitCarried = (
    base: readonly RunTargetSelection[],
    next: readonly RunTargetSelection[],
    keysChosen?: readonly number[],
  ) => {
    const carried = carryHarnessVersions(base, next).map((target, index) =>
      unpickedLogin === undefined || keysChosen || target.credentialId === base[index]?.credentialId
        ? target
        : withoutLogin(target));
    // Only a switch passes `keysChosen`, so every other change emits the cards alone.
    if (keysChosen) emitTargets(carried, keysChosen);
    else emitTargets(carried);
    return carried;
  };
  const onTargetsChange = (next: readonly RunTargetSelection[]) =>
    emitCarried(targets, next);
  const [pendingHarness, setPendingHarness] = useState("");
  const [loadingHarnesses, setLoadingHarnesses] = useState<readonly string[]>([]);
  const [pickRefusal, setPickRefusal] = useState<string | null>(null);
  const harnessId = useId();
  const routeId = useId();
  const harnessLoading = loadingHarnesses.length > 0;
  // No cleanup report: the one page passing this renders the selector for as long as it is mounted itself.
  useEffect(() => {
    onHarnessLoading?.(harnessLoading);
  }, [harnessLoading, onHarnessLoading]);
  const [liveModels, setLiveModels] = useState<Record<string, AgentCatalogModel>>(
    {},
  );
  // The owner's provider last picked: a card with no model yet does not name it.
  const [ownerSource, setOwnerSource] = useState<string>();
  const atCap = maxTargets !== undefined && targets.length >= maxTargets;
  // `dropdown` is for a single pick: its one caller, `plugins.tsx`, passes `maxTargets={1}`.
  const picksInDropdown = dropdown && !targetLocked;
  // At the cap a pick replaces the last target, so that target is not a peer.
  const peers = atCap ? targets.slice(0, -1) : targets;
  // Every BYOK credential the selected targets can route through, fetched
  // once here and shared by each target's combobox (ticket 424, Codex r1).
  const credentialFetcher = useMemo<LoadCredentialModels | undefined>(
    () =>
      loadCredentialModels ??
      (devUserId ? (credentialId, signal) => fetchCredentialModels(credentialId, signal) : undefined),
    [loadCredentialModels, devUserId],
  );
  // By content: a new map of the same keys starts no read and publishes nothing new.
  const storedKeys = [...storedListings.keys()].sort().join(",");
  const storedIds = useMemo(() => new Set(storedKeys ? storedKeys.split(",") : []), [storedKeys]);
  // The selected targets' own credentials lead, so they are asked first (r8).
  const targetCredentialIds = useMemo(() => {
    const active = new Set<string>();
    const ids = new Set<string>();
    for (const target of targets) {
      if (target.credentialSource === "byo_api_key" && target.credentialId) {
        active.add(target.credentialId);
      }
      for (const route of rows.get(target.harness)?.modelRoutes ?? []) {
        if (isByokRoute(route)) {
          ids.add(route.credentialId);
        }
      }
    }
    // On demand, only a key a card names is listed; another is listed when its route is picked.
    const named = new Set(targets.flatMap((target) => (target.credentialId ? [target.credentialId] : [])));
    const rest = Array.from(ids)
      .filter((id) => !active.has(id) && (!onDemandReads || named.has(id)))
      .sort();
    return [...Array.from(active).sort(), ...rest].filter((id) => !storedIds.has(id)).join(",");
  }, [rows, targets, onDemandReads, storedIds]);
  // `listing` is absent for a rejected request (network, non-2xx, bad
  // payload): the id-only fallback stays and the request is retried (r3).
  const [listingRecords, setListingRecords] = useState<ReadonlyMap<string, ListingRecord>>(
    new Map(),
  );
  // Advanced by the expiry timer: the clock the published listings are read at.
  const [clock, setClock] = useState(() => Date.now());
  const inFlightRef = useRef<Map<string, AbortController>>(new Map());
  const inFlightRosterRef = useRef<Map<string, string | undefined>>(new Map());
  const credentialReadSequence = useRef(new Map<string, number>());
  useEffect(() => {
    const inFlight = inFlightRef.current;
    const inFlightRoster = inFlightRosterRef.current;
    return () => {
      for (const controller of inFlight.values()) controller.abort();
      inFlight.clear();
      inFlightRoster.clear();
    };
  }, []);
  // The clock marks aged listings stale; an event or newer roster read asks again.
  const readListings = useMemo(
    () =>
      new Map(
        Array.from(listingRecords).flatMap(([id, record]) =>
          record.listing && !storedIds.has(id) ? [[id, publishedListing(record, clock)] as const] : [],
        ),
      ),
    [listingRecords, clock, storedIds],
  );
  const credentialListings = useMemo(
    () => (storedListings.size ? new Map([...readListings, ...storedListings]) : readListings),
    [readListings, storedListings],
  );
  // The caller merges the stored ones itself, so a row that stops listing a key drops it at once.
  useEffect(() => {
    onCredentialListingsChange?.(readListings);
  }, [readListings, onCredentialListingsChange]);
  // A key the rows list whole is not read: its read in flight stops and its held record goes.
  // Review (this drops a read another card needs), shown invalid: a key is stored only while
  // every selected row naming it holds it whole, so no selected card reads it, and one that
  // stops being stored is read again at once (agent-selector-credential-reads.test.tsx).
  useEffect(() => {
    const held = [...storedIds].filter((id) => inFlightRef.current.has(id) || listingRecords.has(id));
    if (held.length === 0) return;
    for (const id of held) {
      inFlightRef.current.get(id)?.abort();
      inFlightRef.current.delete(id);
      inFlightRosterRef.current.delete(id);
    }
    if (held.some((id) => listingRecords.has(id))) {
      setListingRecords((current) => new Map([...current].filter(([id]) => !held.includes(id))));
    }
  }, [storedIds, listingRecords]);
  // Re-renders do not restart a fetch in flight. A failed HTTP read may retry;
  // a stored listing waits for a listing event or a newer roster read.
  useEffect(() => {
    if (!credentialFetcher || targetCredentialIds === "") return undefined;
    const now = Date.now();
    let nextRetryIn = Infinity;
    const inFlight = inFlightRef.current;
    const missing = targetCredentialIds.split(",").filter((id) => {
      if (inFlight.has(id)) return false;
      const record = listingRecords.get(id);
      if (!record) return true;
      if (record.rosterRecovered || record.refreshAfterRoster) return true;
      const expiresAt = listingExpiresAt(record);
      if (expiresAt === undefined) return false;
      const remaining = expiresAt - now;
      if (record.listing) {
        if (remaining > 0) nextRetryIn = Math.min(nextRetryIn, remaining);
        return false;
      }
      if (remaining <= 0) return true;
      nextRetryIn = Math.min(nextRetryIn, remaining);
      return false;
    });
    const timer =
      nextRetryIn < Infinity
        ? setTimeout(
            () => setClock((previous) => Math.max(previous + 1, Date.now())),
            nextRetryIn,
          )
        : undefined;
    // Each listing is stored as its own request settles (Codex r7): the API
    // serialises a principal's listings, so a fast one is not held behind a slow one.
    for (const credentialId of missing) {
      const controller = new AbortController();
      inFlight.set(credentialId, controller);
      credentialReadSequence.current.set(credentialId, nextPickerReadSequence());
      inFlightRosterRef.current.set(credentialId, rosterObservedAt(rows.values(), credentialId));
      credentialFetcher(credentialId, controller.signal)
        .then(
          (listing): Omit<ListingRecord, "loadedAt"> => ({ listing }),
          (error: unknown) => ({ retryAfterMs: retryAfterOf(error) }),
        )
        .then((result) => {
          if (inFlight.get(credentialId) !== controller) return;
          inFlight.delete(credentialId);
          inFlightRosterRef.current.delete(credentialId);
          const loadedAt = Date.now();
          setListingRecords((current) =>
            new Map(current).set(credentialId, { ...result, loadedAt }),
          );
        });
    }
    return () => {
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [credentialFetcher, targetCredentialIds, listingRecords, clock, rows]);
  // A frame naming the viewer's listings (a sweep or Refresh models): held records are asked
  // again. The stream's ready replay calls this too and is no change, so it is skipped.
  useEffect(() => {
    const subject = liveSubject.listings(viewerId);
    if (!live || !subject || targetCredentialIds === "") return undefined;
    let handled = live.heardRevision(subject);
    return live.add([subject], () => {
      const heard = live.heardRevision(subject);
      if (heard <= handled) return;
      handled = heard;
      for (const controller of inFlightRef.current.values()) controller.abort();
      inFlightRef.current.clear();
      inFlightRosterRef.current.clear();
      setListingRecords(new Map());
    });
  }, [live, viewerId, targetCredentialIds]);
  // A roster read after a held listing is the later word (a refresh reached it): the
  // record is dropped and asked again, once per roster read, never on a timer.
  const askedAfterRoster = useRef(new Map<string, string>());
  useEffect(() => {
    let cancelled = false;
    const refresh: Array<[string, ListingRecord]> = [];
    for (const [id, controller] of inFlightRef.current) {
      const sequences = [...rows.values()].flatMap((row) =>
        row.clientReadSequence !== undefined && row.modelRoutes?.some(
          (route) => isByokRoute(route) && route.credentialId === id && route.catalog.freshness === "fresh",
        ) ? [row.clientReadSequence] : [],
      );
      const newest = sequences.length ? sequences.reduce((latest, value) => Math.max(latest, value)) : undefined;
      const before = inFlightRosterRef.current.get(id);
      const seen = rosterObservedAt(rows.values(), id);
      if (newest !== undefined) {
        if (newest <= (credentialReadSequence.current.get(id) ?? 0)) continue;
      } else if (!before || !seen || Date.parse(seen) <= Date.parse(before)) continue;
      controller.abort();
      inFlightRef.current.delete(id);
      inFlightRosterRef.current.delete(id);
      cancelled = true;
    }
    const dropped = Array.from(listingRecords).filter(([id, record]) => {
      const seen = rosterObservedAt(rows.values(), id);
      if (!seen || !record.listing || askedAfterRoster.current.get(id) === seen) return false;
      if (!rosterReadAfter(seen, record.listing)) return false;
      askedAfterRoster.current.set(id, seen);
      if (record.listing.liveAccountCatalog === true) {
        refresh.push([id, record]);
        return false;
      }
      return true;
    });
    if (dropped.length === 0 && refresh.length === 0 && !cancelled) return;
    // A read already asking again began before this roster read: it is replaced, not awaited.
    for (const [id] of dropped) {
      inFlightRef.current.get(id)?.abort();
      inFlightRef.current.delete(id);
      inFlightRosterRef.current.delete(id);
    }
    setListingRecords((current) => {
      const next = new Map(current);
      for (const [id, record] of dropped) if (next.get(id) === record) next.delete(id);
      for (const [id, record] of refresh) if (next.get(id) === record) next.set(id, { ...record, refreshAfterRoster: true });
      return next;
    });
  }, [rows, listingRecords]);
  const targetRows = useMemo(() => [...rows.values()], [rows]);
  const addable = useMemo(
    () =>
      agents.map((agent) => ({
        agent,
        reason: harnessReason(
          agent,
          rowNamed(rows, agent.name),
          peers,
          targetRows,
          credentials,
          pickHarnessVersions,
        ),
      })),
    [agents, rows, peers, targetRows, credentials, pickHarnessVersions],
  );

  // What a pick resolves against once its models arrive: the latest targets,
  // advanced as soon as a pick lands so two picks resolving together both add.
  const latest = useRef({ rows, targets });
  useEffect(() => {
    latest.current = { rows, targets };
  }, [rows, targets]);
  /** Emits `next`, built from the latest cards, with those cards' releases, not the ones from the
   *  render that started the read. Sets `latest` so a pick landing before the re-render sees it. */
  const applyToLatest = (next: readonly RunTargetSelection[], keysChosen?: readonly number[]) => {
    latest.current = { ...latest.current, targets: emitCarried(latest.current.targets, next, keysChosen) };
  };
  /** The sign-in or own key a new card joins from retained or replaced cards (#1784). */
  const joinOf = (current: readonly RunTargetSelection[]) => {
    const first = (maxTargets !== 1 && maxTargets !== undefined && current.length >= maxTargets
      ? current.slice(0, -1)
      : current)[0];
    return first ? listedCredential(first) : undefined;
  };
  // A card's picked release arrives after the switch; its list decides the model.
  useEffect(() => {
    if (targetLocked || suggested) return;
    const next = targetsOnListedModels(targets, rows);
    if (next !== targets) emitTargets(next);
  }, [targets, rows, emitTargets, targetLocked, suggested]);
  // Picks of different harnesses all land; a newer pick of the same harness,
  // or any newer pick once one target fills the selector, supersedes.
  const pickSeq = useRef(new Map<string, number>());
  // Ends a pick's listing wait, and its live subscription, once a newer pick or unmount supersedes it.
  const pickWaits = useRef(new Map<string, AbortController>());
  // Each listing wait's read-again trigger; a switch moving the cards to another sign-in or key
  // fires them, so a waiting pick stops waiting on the old one's list and reads the new one.
  const pickRereads = useRef(new Map<string, () => void>());
  const targetsJoin = joinOf(targets);
  useEffect(() => {
    for (const reread of pickRereads.current.values()) reread();
  }, [targetsJoin]);
  // Set at unmount, so a pick whose first read answers afterwards starts no listing wait.
  const unmounted = useRef(false);
  useEffect(() => {
    const waits = pickWaits.current;
    unmounted.current = false;
    return () => {
      unmounted.current = true;
      for (const wait of waits.values()) wait.abort();
    };
  }, []);
  /** A newer roster read replaces an older credential read or live failure. */
  async function onLoadAgentModels(...args: Parameters<typeof loadAgentModels>) {
    const calledAt = nextPickerReadSequence();
    const row = await loadAgentModels(...args);
    if (unmounted.current || row.state !== "available") return row;
    const sequence = row.clientReadSequence ?? calledAt;
    const newer = new Set<string>();
    for (const route of row.modelRoutes ?? []) {
      if (!isByokRoute(route) || route.catalog.freshness !== "fresh") continue;
      const previous = credentialReadSequence.current.get(route.credentialId);
      if (previous === undefined || sequence <= previous) continue;
      newer.add(route.credentialId);
      inFlightRef.current.get(route.credentialId)?.abort();
      inFlightRef.current.delete(route.credentialId);
      inFlightRosterRef.current.delete(route.credentialId);
    }
    if (newer.size === 0) return row;
    const settledAt = Date.now();
    setListingRecords((current) => {
      const next = new Map(current);
      for (const id of newer) {
        // A later credential request wins even if it started before this update ran.
        if ((credentialReadSequence.current.get(id) ?? 0) >= sequence) continue;
        const record = current.get(id);
        if (!record || (record.listing?.freshness === "unavailable" && record.listing.liveAccountCatalog === true)) {
          next.set(id, { loadedAt: settledAt, rosterRecovered: true });
        } else if (record.listing?.freshness === "fresh" && record.listing.liveAccountCatalog === true) {
          next.set(id, { ...record, refreshAfterRoster: true });
        }
      }
      return [...next].some(([id, record]) => current.get(id) !== record) ? next : current;
    });
    return row;
  }
  // Rows picks resolved, for a sibling pick landing before `rows` catches up.
  const resolvedRows = useRef(new Map<string, AgentRosterEntry>());
  const { switchingCredential, switchCredential, pickByokRoute } = useCredentialSwitch({
    latest,
    unmounted,
    credentialListings,
    onLoadAgentModels,
    setPickRefusal,
    applyToLatest,
  });

  /** The routes a replaced card's credential can use on the destination. */
  function carriedRoute(agent: AgentRosterEntry, key: string) {
    const credential = credentials?.find((item) => item.id === key && item.usable);
    const native = credential
      ? routeCredentials(agent, credentials).some((item) => item.id === key)
      : !credentials && (agent.satisfyingCredentialId === key ||
        Boolean(agent.credentialChoices?.some((choice) => choice.credentialId === key)));
    const byok = agent.modelRoutes?.find((route) =>
      isByokRoute(route) && route.credentialId === key &&
      !byokRouteRefusal(route, credentialListings.get(key)));
    return { credential, native, byok };
  }

  async function pickHarness(name: string) {
    setPickRefusal(null);
    const key = maxTargets === 1 ? "" : name;
    const seq = (pickSeq.current.get(key) ?? 0) + 1;
    pickSeq.current.set(key, seq);
    pickWaits.current.get(key)?.abort();
    pickWaits.current.delete(key);
    pickRereads.current.delete(key);
    if (maxTargets === 1) {
      // A single pick replaces the one still loading, which must not hold the card any longer.
      setLoadingHarnesses([]);
      // Back on the card's own harness: like any select's current value, it changes and reads nothing.
      if (name === targets[0]?.harness) {
        setPendingHarness("");
        return;
      }
    }
    let wait: AbortController | undefined;
    // A new card uses the sign-in or own key the run's cards are on, so its read names it (#1784).
    let join = joinOf(targets);
    const loaded = rowNamed(rows, name);
    const existing = loaded && join && maxTargets === 1 ? carriedRoute(loaded, join) : undefined;
    const loadedJoin = existing && !existing.native && !existing.byok ? undefined : join;
    // Re-read on purpose (#1784 review): `join`'s list loads only once a read names it, and a
    // harness that cannot use `join` is a disabled option ("different satisfying credential").
    const loadedNamesJoin =
      !loadedJoin ||
      loaded?.satisfyingCredentialId === loadedJoin ||
      (loaded !== undefined &&
        rowCredentials(targets, rowKeyOf(loaded)).split(",").includes(loadedJoin));
    if (loaded && !listingFor(loaded, loadedJoin) && loadedNamesJoin) {
      addHarness(name, agentForCredential(loaded, loadedJoin), targetRows, targets);
      // Every pick re-reads the agent's models, so a kept row never ages.
      void onLoadAgentModels(name, loadedJoin).catch(() => undefined);
      return;
    }
    // A harness picked before, unchanged since: its card lands as after a read, and one still runs
    // behind it for what sends no event. That read moves no target, so a choice made meanwhile stays.
    const held = heldAgentModels?.(name, join, credentials);
    if (held?.state === "available" && !listingFor(held, join)) {
      resolvedRows.current.set(name, held);
      const known = new Map([...resolvedRows.current, ...rows]).set(name, held);
      addHarness(name, agentForCredential(held, join), [...known.values()], targets);
      void onLoadAgentModels(name, join).catch(() => undefined);
      return;
    }
    setPendingHarness(name);
    setLoadingHarnesses((loading) => [...loading.filter((n) => n !== name), name]);
    try {
      let row: AgentRosterEntry | undefined;
      // A switch that lands during the read moves the cards, so the row is read again naming their
      // sign-in or key.
      while (row === undefined) {
        const named = join;
        // This runs in a click handler, not render; it records when the read began, so a change during it is caught.
        // eslint-disable-next-line react-hooks/purity
        const readAt = Date.now();
        let read = await onLoadAgentModels(name, named);
        if (unmounted.current) return;
        // The run's sign-in or key has no stored list yet: re-read when the main VM stores one, or say
        // it has not once the wait runs out; a switch that landed during the read skips the wait.
        if (listingFor(read, named) && joinOf(latest.current.targets) === named) {
          if (seq !== pickSeq.current.get(key)) return;
          setPickRefusal(`${name}: ${catalogUnavailableReasonLabel("listing")}`);
          const listings = liveSubject.listings(viewerId);
          wait = new AbortController();
          pickWaits.current.set(key, wait);
          read = await readUntil(live, {
            subjects: listings ? [listings] : [],
            read: () => onLoadAgentModels(name, named),
            done: (next) => !listingFor(next, named),
            deadlineMs: LISTING_DEADLINE_MS,
            timeout: () => new Error(listingStalledMessage(name)),
            cancelled: () =>
              seq !== pickSeq.current.get(key) || joinOf(latest.current.targets) !== named,
            since: readAt,
            signal: wait.signal,
            onReread: (run) => pickRereads.current.set(key, run),
          });
          if (seq !== pickSeq.current.get(key)) return;
        }
        join = joinOf(latest.current.targets);
        // Every read lists the preferred sign-in, which is the row's satisfying one, so only a move
        // to another sign-in or key costs a read, and a pick whose wait a move ended reads the new one.
        if (
          !listingFor(read, join) &&
          (!join || join === named || join === read.satisfyingCredentialId)
        ) row = read;
      }
      resolvedRows.current.set(name, row);
      if (seq !== pickSeq.current.get(key)) return;
      setPickRefusal(null);
      const view = latest.current;
      const known = new Map([...resolvedRows.current, ...view.rows]).set(name, row);
      // The card joins on `join`, so it is judged by that key's list, not the default's.
      addHarness(name, agentForCredential(row, join), [...known.values()], view.targets);
    } catch (error) {
      if (seq !== pickSeq.current.get(key) || wait?.signal.aborted) return;
      setPendingHarness("");
      setPickRefusal(`${name}: ${error instanceof Error ? error.message : String(error)}`);
    } finally {
      if (wait && pickWaits.current.get(key) === wait) {
        pickWaits.current.delete(key);
        pickRereads.current.delete(key);
      }
      setLoadingHarnesses((loading) => loading.filter((n) => n !== name));
    }
  }

  function addHarness(
    name: string,
    agent: AgentRosterEntry,
    roster: readonly AgentRosterEntry[],
    current: readonly RunTargetSelection[],
  ) {
    const atLimit = maxTargets !== undefined && current.length >= maxTargets;
    const others = atLimit ? current.slice(0, -1) : current;
    const land = (next: readonly RunTargetSelection[], keysChosen?: readonly number[]) => {
      latest.current = { ...latest.current, targets: emitCarried(current, next, keysChosen) };
    };
    const reason = harnessReason(
      agent,
      agent,
      others,
      roster,
      credentials,
      pickHarnessVersions,
    );
    if (reason) {
      setPendingHarness("");
      // The option was enabled on its verdict; its full row refuses it.
      setPickRefusal(`${name}: ${reason}`);
      return;
    }
    const sibling = others.find((target) => target.harness === name);
    if (sibling && pickHarnessVersions && agent.harnessVersions) {
      // Same route and model, a second release to pick.
      const next = [...others, withHarnessVersion(sibling, undefined)];
      emitTargets(next);
      latest.current = { ...latest.current, targets: next };
      setPendingHarness("");
      return;
    }
    const selected = others[0];
    const selectedAgent = roster.find(
      (candidate) => candidate.name === selected?.harness,
    );
    const joiningGateway = agentUsesGatewayRoute(
      selectedAgent,
      selected?.providerModelId,
      selected?.gateway,
      selected?.credentialId,
    );
    const target = targetFor(
      agent,
      joiningGateway ? selected?.providerModelId : undefined,
      joiningGateway ? "litellm" : undefined,
      joiningGateway ? selected?.credentialId : undefined,
      pickHarnessVersions && needsExactRelease(agent),
      credentials,
      endpoints,
    );
    if (!target) return;
    const replaced = maxTargets === 1 && atLimit ? current[0] : undefined;
    const key = replaced?.credentialId;
    const carried = key ? carriedRoute(agent, key) : undefined;
    if (key && carried?.byok && (!carried.native || replaced?.gateway === "litellm")) {
      land([targetForByokRoute(agent, { harness: name }, carried.byok, credentialListings.get(key))], [0]);
      setPendingHarness("");
      return;
    }
    if (carried?.native) {
      land([carried.credential ? targetForCredential(agent, target, carried.credential) : target], [0]);
      setPendingHarness("");
      return;
    }
    const routed = agentUsesOrderedRoute;
    const selectionIsOrdered = selectionUsesOrderedRoute(others, roster);
    const canJoinOrdered =
      others.length === 0 || (selectionIsOrdered && routed(agent));
    const selectedCredential = credentials?.find(
      (credential) => credential.id === selected?.credentialId,
    );
    const joiningTarget =
      canJoinOrdered && !joiningGateway && selectedCredential
        ? targetForCredential(agent, target, selectedCredential)
        : canJoinOrdered && !joiningGateway && selected?.credentialId
          ? {
              ...target,
              credentialId: selected.credentialId,
              ...(selected.credentialSource
                ? { credentialSource: selected.credentialSource }
                : {}),
            }
        : target;
    // A non-joinable agent replaces the selection; stranding it behind remove
    // cost the principal a session (2026-08-26).
    land(canJoinOrdered ? [...others, joiningTarget] : [target]);
    setPendingHarness("");
  }

  // The pick refusal shows under the harness picker, or in its place on a locked join, where only
  // the route can change.
  const refusalAlert = pickRefusal ? (
    <p role="alert" className="font-mono text-[10.5px] text-warn">
      {pickRefusal}
    </p>
  ) : null;

  // What each card hands the controls above it; a drop-down pick has at most one card.
  const cardPicks: { route?: ReactNode; summary: string; list?: ReactNode; beside?: ReactNode }[] = [];
  const cardList = (
      <ol aria-label="Selected run targets" className={cn("grid min-w-0 gap-2", picksInDropdown && "w-full")}>
        {targets.map((target, index) => {
          const key = cardRowKey(target);
          const versionFallback = versionFallbackRows?.get(key);
          const hostRow = rows.get(key) ?? versionFallback;
          // The card is judged by the key listings read here, whether or not its host put them on the row.
          const rosterAgent = hostRow && rosterWithListings([hostRow], credentialListings)[0];
          const rowError = rowErrors.get(key);
          if (!rosterAgent) {
            if (picksInDropdown) {
              cardPicks.push({ summary: target.providerModelId ?? "Choose a model" });
            }
            return (
              <li
                key={`${target.harness}-${index}`}
                className="grid min-w-0 justify-items-start gap-1.5 rounded-sm border border-border-soft p-2"
              >
                <span className="sr-only">Target {index + 1}</span>
                {picksInDropdown ? null : <span className="font-mono text-[11px] text-muted">{target.harness}</span>}
                <span
                  role={rowError ? "alert" : "status"}
                  className={`font-mono text-[10px] ${rowError ? "text-warn" : "text-faint"}`}
                >
                  {rowError
                    ? `${target.harness}: ${rowError.message}`
                    : `loading ${target.harness} models…`}
                </span>
                {targetLocked || suggested ? null : (
                  <button
                    type="button"
                    className="font-mono text-[10px] text-faint hover:text-err"
                    aria-label={`Remove ${target.harness} target`}
                    disabled={switchingCredential}
                    onClick={() =>
                      onTargetsChange(targets.filter((_item, itemIndex) => itemIndex !== index))
                    }
                  >
                    remove
                  </button>
                )}
              </li>
            );
          }
          const agent = agentForCredential(
            rosterAgent,
            target.gateway ? undefined : target.credentialId,
          );
          const gatewayModel = gatewayModelId(agent);
          const offersNativeRoute =
            Boolean(agent.satisfyingCredentialId) ||
            (agent.credentialChoices?.length ?? 0) > 0;
          // The roster row, not the picked view: the route list spans every provider.
          const routeChoices = routeCredentials(rosterAgent, credentials);
          const byokRoutes = (agent.modelRoutes ?? []).filter(isByokRoute);
          const choiceMissing =
            unpickedLogin === undefined &&
            (Boolean(agent.credentialChoiceRequired) || needsKeyPick(agent, target)) &&
            !target.gateway &&
            !target.credentialId;
          const routeRefusals = new Map(
            routeChoices.map((credential) => [
              credential.id,
              credentialRouteRefusal(credential, targets, targetRows),
            ]),
          );
          const chosenCredential = routeChoices.find(
            (credential) => credential.id === target.credentialId,
          );
          // A deleted or unusable current credential must stay repairable even
          // when a single replacement remains (Codex, PR 346).
          const currentCredentialGone =
            credentials !== undefined &&
            target.credentialId !== undefined &&
            !target.gateway &&
            (chosenCredential === undefined || !chosenCredential.usable);
          const models = agent.modelCatalog.models;
          const nativeModelIds = new Set(
            models?.map((model) => model.providerModelId) ??
              agent.modelCatalog.choices,
          );
          const gatewayModels = agent.gatewayModels?.models?.filter(
            (model) => !nativeModelIds.has(model.providerModelId),
          );
          const gatewayModelIds = new Set(
            gatewayModels?.map((model) => model.providerModelId),
          );
          const gatewayChoices = agent.gatewayModels?.choices.filter(
            (choice) =>
              !nativeModelIds.has(choice) && !gatewayModelIds.has(choice),
          );
          const gatewayModelIsListed = [...(models ?? []), ...(gatewayModels ?? [])]
            .some((model) => model.providerModelId === gatewayModel) ||
            agent.modelCatalog.choices.includes(gatewayModel ?? "") ||
            Boolean(agent.gatewayModels?.choices.includes(gatewayModel ?? ""));
          const liveModel = endpointPick(target) || (target.gateway && target.credentialId)
            ? undefined
            : liveModels[target.providerModelId ?? ""];
          const selectedModel = pickedCatalogModel(
            agent,
            target,
            agentUsesGatewayRoute(agent, target.providerModelId, target.gateway, target.credentialId),
          ) ?? liveModel;
          const selfHostedTarget = agentOffersSelfHostedModel(
            agent,
            target.providerModelId,
          );
          // Route entries are sources (Dave, 2026-09-16): one per platform
          // provider and per self-hosted server; LiteLLM itself is never listed.
          const ownerKeysProviders = [
            ...new Set([
              ...(agent.gatewayModels?.models ?? []).map(
                (model) => model.provider ?? OWNER_KEYS_PROVIDER,
              ),
              ...(gatewayModel ? [OWNER_KEYS_PROVIDER] : []),
            ]),
          ].sort((left, right) => providerLabel(left).localeCompare(providerLabel(right)));
          const selfHostedSources = uniqueSelfHostedSources(agent, endpoints);
          // Listed, not proven: a stale server's alias still selects its route so
          // the disabled row and its reason stay visible.
          const selfHostedListed = (agent.selfHostedModels?.models ?? []).some(
            (model) => model.providerModelId === target.providerModelId,
          );
          // The alias a server entry selects: the current one if it is that
          // server's, else the server's first available alias.
          const selfHostedPickFor = (key: string): string | undefined => {
            const served = (agent.selfHostedModels?.models ?? []).filter(
              (model) => selfHostedSource(endpoints, model.providerModelId).key === key,
            );
            const keep =
              selfHostedListed && selfHostedSource(endpoints, target.providerModelId).key === key
                ? served.find((model) => model.providerModelId === target.providerModelId)
                : undefined;
            const pick = keep?.available ? keep : served.find((model) => model.available);
            return selfHostedCatalogFresh(agent) ? pick?.providerModelId : undefined;
          };
          // Every ordered target moves to that alias, so a peer that cannot run it
          // disables the entry (Codex P1, PR 413 r10).
          const selfHostedRefusalFor = (key: string): string | undefined => {
            const pick = selfHostedPickFor(key);
            if (!pick) {
              const served = (agent.selfHostedModels?.models ?? []).filter(
                (model) => selfHostedSource(endpoints, model.providerModelId).key === key,
              );
              const reason =
                agent.selfHostedModels?.reason ??
                served.find((model) => model.availabilityReason)?.availabilityReason;
              return reason ? probeReasonLabel(reason) : "no selectable model";
            }
            const blocked = targets.find((item, itemIndex) => {
              if (itemIndex === index) return false;
              const itemAgent = targetRows.find((candidate) => candidate.name === item.harness);
              return !itemAgent || !agentUsesGatewayRoute(itemAgent, pick, "litellm");
            });
            return blocked ? `cannot run ${blocked.harness}` : undefined;
          };
          // A gateway pick outside the embedded page came from the live
          // OpenRouter search (Codex P1, PR 413 r3), so it stays on that route.
          const embeddedRow = (agent.gatewayModels?.models ?? []).find(
            (model) => model.providerModelId === target.providerModelId,
          );
          // An unstamped embedded row is the owner's key's.
          const targetProvider =
            (embeddedRow ? (embeddedRow.provider ?? OWNER_KEYS_PROVIDER) : undefined) ??
            liveModel?.provider ??
            (target.providerModelId &&
            target.gateway === "litellm" &&
            ownerKeysProviders.includes(OWNER_KEYS_PROVIDER)
              ? OWNER_KEYS_PROVIDER
              : undefined);
          // The model a provider entry selects: the current one if it is that
          // provider's, else its first available row, else OpenRouter's smoke model.
          const currentRow = (agent.gatewayModels?.models ?? []).find(
            (model) => model.providerModelId === target.providerModelId,
          );
          // Only an embedded, available row or the smoke model is reused: a
          // live-only id has no gateway proof to carry (Codex, PR 413 r10/r12).
          const currentUsable = currentRow
            ? currentRow.available
            : target.providerModelId === gatewayModel;
          const ownerKeysRows = (provider: string) =>
            (agent.gatewayModels?.models ?? []).filter(
              (model) => (model.provider ?? OWNER_KEYS_PROVIDER) === provider,
            );
          // The owner's list is sorted by letter, so no row of it is picked; the smoke model
          // stands only where there is no list.
          const ownerKeysPickFor = (provider: string): string | undefined =>
            (targetProvider === provider && currentUsable ? target.providerModelId : undefined) ??
            // Else the one a peer already has from that list: it was picked, and the cards share it.
            targets.find((item) => item.gateway === "litellm" && ownerKeysRows(provider).some(
              (model) => model.available && model.providerModelId === item.providerModelId))?.providerModelId ??
            (provider === OWNER_KEYS_PROVIDER && ownerKeysRows(provider).length === 0 ? gatewayModel : undefined);
          // Every ordered target moves to that model, so a peer that cannot run
          // it disables the entry (Codex P1/P2, PR 413 r3).
          const ownerKeysRefusalFor = (provider: string): string | undefined => {
            const pick = ownerKeysPickFor(provider) ??
              ownerKeysRows(provider).find((model) => model.available)?.providerModelId;
            if (!pick) return "no selectable model";
            const blocked = targets.find((item, itemIndex) => {
              if (itemIndex === index) return false;
              const itemAgent = targetRows.find((candidate) => candidate.name === item.harness);
              return !itemAgent || !agentUsesGatewayRoute(itemAgent, pick, "litellm");
            });
            return blocked ? `cannot run ${blocked.harness}` : undefined;
          };
          const boundStudio =
            !ownRoutesOnly &&
            target.gateway === "litellm" &&
            !target.credentialId &&
            target.providerModelId
              ? studioModels.get(target.providerModelId)
              : undefined;
          let selfHostedRouteKey: string | undefined;
          if (selfHostedListed) {
            selfHostedRouteKey = selfHostedSource(endpoints, target.providerModelId).key;
          } else if (
            !ownRoutesOnly &&
            target.gateway === "litellm" &&
            !target.credentialId &&
            target.providerModelId
          ) {
            if (boundStudio) {
              selfHostedRouteKey = `endpoint:${boundStudio.endpointId}`;
            } else if (isSelfHostedAlias(target.providerModelId)) {
              selfHostedRouteKey = selfHostedSource(endpoints, target.providerModelId).key;
            }
          }
          const routeValue: string =
            target.gateway === "litellm" &&
            target.credentialId &&
            byokRoutes.some((r) => r.credentialId === target.credentialId)
              ? `byok:${target.credentialId}`
              : selfHostedRouteKey !== undefined
                ? `self-hosted:${selfHostedRouteKey}`
                : target.gateway === "litellm"
                  ? `owner_keys:${targetProvider ?? (ownerKeysProviders.find((each) => each === ownerSource)
                      ?? ownerKeysProviders[0] ?? OWNER_KEYS_PROVIDER)}`
                  : routeChoices.some((c) => c.id === target.credentialId)
                    ? (target.credentialId ?? "credential")
                    // Review finding (a ternary here) declined, PR 4762: one more step of this chain.
                    : unpickedLogin !== undefined && !target.credentialId
                      ? "unpicked"
                      : "credential";
          const pickerSource = routeValue.startsWith("byok:")
            ? routeValue
            : routeValue.startsWith("self-hosted:")
              ? routeValue
              : routeValue.startsWith("owner_keys:")
                ? `provider:${routeValue.slice("owner_keys:".length)}`
                : offersNativeRoute
                  ? DIRECT_SOURCE
                  : null;
          // Failed own-key routes stay disabled with their reason; other unavailable
          // sources stay hidden unless they are the current route.
          const offered = (value: string, refusal: string | undefined) =>
            ownRoutesOnly || !refusal || value === routeValue;
          // The fallback selects follow the route dropdown too (Codex P2, PR 413 r8).
          const showNativeRows = pickerSource === null || pickerSource === DIRECT_SOURCE;
          const showOwnerKeysRows = pickerSource === null || pickerSource.startsWith("provider:");
          const selfHostedOnly = pickerSource?.startsWith("self-hosted:")
            ? pickerSource.slice("self-hosted:".length)
            : pickerSource === null
              ? undefined
              : "";
          // A kept pick no option lists shows disabled, so a select never displays a model the
          // card does not hold (PR 2688 r1).
          const pickIsAnOption =
            !target.providerModelId ||
            [
              ...(showNativeRows
                ? [...(models ?? []).map((model) => model.providerModelId), ...agent.modelCatalog.choices]
                : []),
              ...(showOwnerKeysRows
                ? [...(gatewayModels ?? []).map((model) => model.providerModelId), ...(gatewayChoices ?? []), gatewayModel]
                : []),
              ...(selfHostedOnly === ""
                ? []
                : (agent.selfHostedModels?.models ?? []).map((model) => model.providerModelId)),
            ].includes(target.providerModelId);
          // Review finding declined (PR 2700 follow-up): no gateway list can mark a gateway pick here,
          // since a row with gateway models gets the search box (`searchesOpenRouter`), whose own flag
          // marks it. Only a list that proves absence says "not offered": the key's read list or a
          // whole native list, never another release's.
          const provenAbsent = !suggested && (
            ownKeyRouteLacksModel(agent, target.providerModelId, target.credentialId) ||
            (showNativeRows && nativeListIsWhole(agent)));
          const unlistedPick = pickIsAnOption ? null : (
            <option value={target.providerModelId} disabled>
              {target.providerModelId}
              {provenAbsent ? " — not offered" : ""}
            </option>
          );
          const sourceCount =
            (ownRoutesOnly ? 0 : ownerKeysProviders.length) +
            selfHostedSources.length +
            byokRoutes.length +
            (offersNativeRoute ? 1 : 0);
          // A BYOK route's freshness note is its own (ticket 424 finding 2):
          // the platform note never speaks for a route it does not fund.
          const activeByokRoute = pickerSource?.startsWith("byok:")
            ? byokRoutes.find((route) => `byok:${route.credentialId}` === pickerSource)
            : undefined;
          const ownerKeysNoteActive =
            pickerSource === null ||
            pickerSource === DIRECT_SOURCE ||
            Boolean(pickerSource?.startsWith("provider:"));
          const unavailableReason = selfHostedTarget
            ? undefined
            : selectedModel && !selectedModel.available
              ? (catalogUnavailableReasonLabel(
                  selectedModel.availabilityReason,
                  agent.credentialProvider,
                ) ?? selectedModel.availabilityReason)
              : activeByokRoute
                ? activeByokRoute.catalog.freshness &&
                  activeByokRoute.catalog.freshness !== "fresh"
                  ? (catalogUnavailableReasonLabel(
                      activeByokRoute.catalog.reason,
                      activeByokRoute.provider,
                    ) ?? activeByokRoute.catalog.reason)
                  : undefined
                : ownerKeysNoteActive &&
                    (agent.modelCatalog.reason ||
                      (agent.modelCatalog.freshness && agent.modelCatalog.freshness !== "fresh"))
                  ? (catalogUnavailableReasonLabel(
                      agent.modelCatalog.reason,
                      agent.credentialProvider,
                    ) ?? agent.modelCatalog.reason)
                  : undefined;
          // Only the search below lists an own-key route's models, so any row with one
          // uses it (a plugin's langgraph, an account with a key beside or without a sign-in).
          const hasOwnKeyRoute = byokRoutes.length > 0;
          // 193: a gateway-only row searches the same platform OpenRouter
          // catalog a BYO credential does; no credential path is required.
          const searchesOpenRouter =
            agent.credentialProvider === "openrouter" ||
            agent.modelCatalog.state === "gateway_proven" ||
            Boolean(agent.gatewayModels) ||
            hasOwnKeyRoute;
          // Embedded staleness must never disable the live picker itself
          // (CodeRabbit major, PR 236) -- a fresh search can still resolve it.
          const liveSearchAvailable = searchesOpenRouter && Boolean(devUserId);
          // A stored CLI list (main VM): past the listing wait's deadline, or failed,
          // the card says so. Refresh lives on Settings credentials.
          const listedCatalog = agent.modelCatalog.userListed ? agent.modelCatalog : undefined;
          // The row's wait may be another sign-in's; only this card's own listing stalls it.
          const listingStalled =
            listedCatalog?.reason === "listing" && Boolean(rosterAgent.listingWait?.stalled);
          // A rejected read of the picked key's list leaves a card list that cannot judge: say so (STA-872).
          // Review (shown invalid): a listed pick's own reason keeps its own line on the card, and the
          // read did fail, so it is said even when the cut page names the pick.
          const listRead = activeByokRoute?.credentialId ? listingRecords.get(activeByokRoute.credentialId) : undefined;
          const unreadList = listRead && !listRead.listing && !listRead.rosterRecovered && activeByokRoute &&
            (activeByokRoute.catalog.truncated || ownKeyRouteUnread(activeByokRoute))
            ? `${byokRouteLabel(activeByokRoute)}: The model list could not be read.`
            : undefined;
          // The main VM lists only its baked CLI: the wait is the sign-in's, and a
          // pick with no list of its own shows the newest list, named by its release.
          const shownReason = listingStalled
            ? listingStalledMessage(target.harness)
            : (unreadList ?? unavailableReason);
          const cardVersion = resolvedHarnessVersion(targetRows, target);
          const comparisonCard = targets.some((other, otherIndex) =>
            otherIndex !== index && other.harness === target.harness);
          // A campaign start needs no pin: with no release to pick it runs unpinned.
          const pinRequiredFor = comparisonCard ? "comparison" : undefined;
          const listedElsewhere =
            listedCatalog?.freshness === "fresh" &&
            listedCatalog.listedRelease !== undefined &&
            listedCatalog.listedRelease !== cardVersion
              ? listedCatalog.listedRelease
              : undefined;
          const nothingSelectable =
            !liveSearchAvailable &&
            agent.modelCatalog.freshness !== "fresh" &&
            agent.gatewayModels?.freshness !== "fresh" &&
            !firstSelfHostedModel(agent);
          // Every route the card can take; `name` is the short form the drop-down's button shows.
          type RouteOption = { value: string; label: string; name: string; refusal?: string };
          let credentialOptions: RouteOption[] = [];
          if (routeChoices.length > 0) {
            credentialOptions = routeChoices.map((credential) => ({
              value: credential.id,
              label: credentialRouteLabel(credential),
              name: credential.label,
              refusal: routeRefusals.get(credential.id),
            }));
          } else if (offersNativeRoute && unpickedLogin === undefined) {
            credentialOptions = [{ value: "credential", label: nativeRouteLabel(agent), name: nativeRouteLabel(agent) }];
          }
          const routeOptions: RouteOption[] = [
            ...(unpickedLogin === undefined ? [] : [{ value: "unpicked", label: unpickedLogin, name: unpickedLogin }]),
            ...credentialOptions,
            ...byokRoutes.map((route) => {
              const refusal = byokRouteRefusal(
                route,
                route.credentialId
                  ? credentialListings.get(route.credentialId)
                  : undefined,
              );
              // Credential labels are editable; the id tail keeps two apart (Codex P2, PR 413 r10).
              const twin = byokRoutes.some(
                (other) => other !== route && byokRouteLabel(other) === byokRouteLabel(route),
              );
              const name = `${byokRouteLabel(route)}${twin ? ` · ${route.credentialId?.slice(0, 8)}` : ""}`;
              return {
                value: `byok:${route.credentialId}`,
                label: name,
                name,
                refusal: refusal && (catalogUnavailableReasonLabel(refusal, route.provider) ?? refusal),
              };
            }),
            ...(ownRoutesOnly ? [] : ownerKeysProviders).flatMap((provider) => {
              const refusal = ownerKeysRefusalFor(provider);
              if (!offered(`owner_keys:${provider}`, refusal)) return [];
              const name = ownerKeysProviderLabel(provider);
              return [{ value: `owner_keys:${provider}`, label: name, name, refusal }];
            }),
            ...(ownRoutesOnly ? [] : selfHostedSources).flatMap((sourceEntry) => {
              const refusal = selfHostedRefusalFor(sourceEntry.key);
              if (!offered(`self-hosted:${sourceEntry.key}`, refusal)) return [];
              return [{ value: `self-hosted:${sourceEntry.key}`, label: sourceEntry.label, name: sourceEntry.label, refusal }];
            }),
          ];
          const keepsSelfHostedRoute =
            !ownRoutesOnly &&
            !selfHostedListed &&
            selfHostedRouteKey !== undefined;
          if (keepsSelfHostedRoute && !routeOptions.some((option) => option.value === routeValue)) {
            const boundEndpoint = boundStudio
              ? endpoints?.find((candidate) => candidate.id === boundStudio.endpointId)
              : undefined;
            const kind = boundEndpoint?.serverKind
              ? serverKindLabel(boundEndpoint.serverKind)
              : "Self-hosted";
            const label = boundEndpoint
              ? `${kind} · ${boundEndpoint.label}`
              : selfHostedSource(endpoints, target.providerModelId).label;
            // Review finding shown invalid (PR 4891): when !selfHostedListed, runTargetRefusal
            // returns routeLacksModelRefusal because agentOffersSelfHostedModel is false and
            // gatewayPickPastPage returns false for sh- aliases; ordinary launch blocks on it
            // and team submission refuses via jobs.py:1121 (_MISSING_ENDPOINT_MODEL).
            routeOptions.push({ value: routeValue, label, name: label, refusal: "no selectable model" });
          }
          const holdsNoRoute = routeValue === "credential" && routeOptions.length > 0 &&
            !routeOptions.some((option) => option.value === routeValue);
          // A plugin pick takes only the caller's own key or sign-in, and this route is neither.
          const needsOwnRoute = ownRoutesOnly && !routeValue.startsWith("byok:") &&
            routeValue !== target.credentialId && routeValue !== "credential";
          /** Puts `next` in this card's place. */
          const changeTarget = (next: RunTargetSelection) =>
            onTargetsChange(targets.map((item, itemIndex) => (itemIndex === index ? next : item)));
          /** Moves the card, or every gateway card, onto the route `value` names. */
          const pickRoute = (value: string) => {
            if (value === "unpicked") {
              changeTarget(withoutLogin(target));
              return;
            }
            if (value.startsWith("byok:")) {
              const byok = byokRoutes.find(
                (r) => `byok:${r.credentialId}` === value,
              );
              if (!byok) return;
              void pickByokRoute(index, byok);
              return;
            }
            if (value.startsWith("self-hosted:")) {
              const key = value.slice("self-hosted:".length);
              if (selfHostedRefusalFor(key)) return;
              const next = selfHostedPickFor(key);
              // One exact model across gateway targets (runTargetRefusal).
              onTargetsChange(
                targets.map((item) => ({
                  harness: item.harness,
                  ...(next ? { providerModelId: next } : {}),
                  gateway: "litellm" as const,
                })),
              );
              return;
            }
            const ownerKeysPick = value.startsWith("owner_keys:")
              ? value.slice("owner_keys:".length)
              : undefined;
            const chosen = routeChoices.find(
              (c) => c.id === value,
            );
            if (ownerKeysPick && ownerKeysRefusalFor(ownerKeysPick)) {
              return;
            }
            if (ownerKeysPick) setOwnerSource(ownerKeysPick);
            const ownerKeysNext = ownerKeysPick
              ? ownerKeysPickFor(ownerKeysPick)
              : undefined;
            if (
              chosen &&
              credentialRouteRefusal(chosen, targets, targetRows)
            ) {
              return;
            }
            if (chosen) {
              void switchCredential(chosen);
              return;
            }
            onTargetsChange(
              targets.map((item, itemIndex) => {
                if (ownerKeysPick) {
                  // One exact model across platform-gateway targets
                  // (runTargetRefusal), so every target takes the pick.
                  return {
                    harness: item.harness,
                    ...(ownerKeysNext
                      ? { providerModelId: ownerKeysNext }
                      : {}),
                    gateway: "litellm" as const,
                  };
                }
                if (itemIndex !== index) return item;
                return targetFor(
                  agent,
                  undefined,
                  undefined,
                  undefined,
                  false,
                  credentials,
                  endpoints,
                ) ?? item;
              }),
            );
          };
          const searchable = searchesOpenRouter &&
            Boolean(models || gatewayModels || agent.modelCatalog.choices.length > 0 ||
              gatewayChoices?.length || gatewayModel || hasOwnKeyRoute || agent.selfHostedModels);
          const listsModels = searchable || Boolean(models || gatewayModels ||
            agent.modelCatalog.choices.length > 0 || gatewayChoices?.length || gatewayModel || agent.selfHostedModels);
          const notOfferedPick =
            ownKeyRouteLacksModel(agent, target.providerModelId, target.credentialId) ||
            gatewayPickNotOffered(agent, target.providerModelId, target.gateway, target.credentialId) ||
            (!searchesOpenRouter && !pickIsAnOption && provenAbsent);
          if (picksInDropdown) {
            const removedMatch =
              removedCredential && removedCredential.id === target.credentialId
                ? removedCredential
                : undefined;
            const routeMissing = !routeOptions.some((option) => option.value === routeValue);
            const route = (
              <div className="grid w-full min-w-0 gap-1">
                <label
                  htmlFor={routeId}
                  className="font-mono text-[10.5px] text-faint"
                >
                  Credential / route
                </label>
                <select
                  id={routeId}
                  aria-label="Credential / route"
                  className="h-7 min-w-0 max-w-full rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted disabled:opacity-50"
                  disabled={isLoading || harnessLoading || switchingCredential || routeOptions.length === 0}
                  value={routeValue}
                  onChange={(event) => {
                    if (event.target.value !== routeValue) pickRoute(event.target.value);
                  }}
                >
                  {removedMatch && routeMissing ? (
                    <option value={routeValue} disabled>
                      {removedMatch.label} — removed
                    </option>
                  ) : needsOwnRoute ? (
                    <option value={routeValue} disabled>
                      choose your API key or sign-in…
                    </option>
                  ) : routeOptions.length === 0 ? (
                    <option value={routeValue} disabled>
                      no credential
                    </option>
                  ) : routeMissing ? (
                    <option value={routeValue} disabled>
                      choose a credential…
                    </option>
                  ) : null}
                  {routeOptions.map((option) => (
                    <option key={option.value} value={option.value} disabled={Boolean(option.refusal)}>
                      {option.label}
                      {option.refusal ? ` (${option.refusal})` : ""}
                    </option>
                  ))}
                </select>
              </div>
            );
            const mark = notOfferedPick ? " — not offered" : "";
            const modelSummary = target.providerModelId
              ? `${selectedModel?.displayName ?? target.providerModelId}${mark}`
              : "Choose a model";
            const list = listsModels ? (
              <OpenRouterModelCombobox
                // A harness pick starts its list over, as it re-makes a card.
                key={`${target.harness}-${index}`}
                id={`target-${index}-model`}
                label={`${target.harness} model`}
                agent={agent}
                value={target.providerModelId ?? ""}
                // Only an own-key route stamps its rows with a credential. A gateway pick keeps naming
                // its key once that route is gone, so no other route's row reads as the pick.
                credentialId={target.gateway === "litellm" || byokRoutes.some((route) => route.credentialId === target.credentialId) ? target.credentialId : undefined}
                disabled={(searchable || Boolean(models || gatewayModels)) && nothingSelectable}
                endpoints={endpoints}
                source={pickerSource}
                devUserId={searchable ? devUserId : undefined}
                credentialListings={credentialListings}
                searchOnDemand={onDemandReads}
                notOffered={notOfferedPick}
                onSelect={(option: OpenRouterModelOption) => {
                  if (searchable && !option.credentialId) {
                    setLiveModels((current) => ({
                      ...current,
                      [option.providerModelId]: liveModelFromOption(option),
                    }));
                  }
                  changeTarget(searchable
                    ? targetForSelectedOption(agent, target, option)
                    : targetForModel(agent, target, option.providerModelId));
                }}
              />
            ) : undefined;
            cardPicks.push({
              route,
              summary: modelSummary,
              list,
              beside: (
                <LaunchOptionControls
                  part="effort"
                  agent={agent}
                  target={target}
                  model={selectedModel}
                  onChange={changeTarget}
                />
              ),
            });
          }
          return (
            <li
              key={`${target.harness}-${index}`}
              className={cn("grid min-w-0 justify-items-start gap-1.5", !picksInDropdown && "rounded-sm border border-border-soft p-2")}
            >
              <span className="sr-only">Target {index + 1}</span>
              {picksInDropdown ? null : (
                <span className="font-mono text-[11px] text-muted">
                  {target.harness}
                </span>
              )}
              {pickHarnessVersions && agent.harnessVersions ? (
                <HarnessVersionPicker
                  harness={target.harness}
                  admin={capabilities.isAdmin}
                  devUserId={viewerId}
                  disabled={targetLocked}
                  versions={agent.harnessVersions}
                  value={target.harnessVersion}
                  pinRequiredFor={pinRequiredFor}
                  error={versionFallback && rowError
                    ? rowError.message
                    : harnessVersionError?.index === index ? harnessVersionError.message : undefined}
                  retryable={Boolean(versionFallback && rowError instanceof ApiRequestError && rowError.status === 503)}
                  onChange={(version) =>
                    emitTargets(
                      targets.map((item, itemIndex) =>
                        itemIndex === index ? withHarnessVersion(item, version) : item,
                      ),
                    )
                  }
                />
              ) : null}
              <div data-launch-step="credential" className="grid min-w-0 gap-1">
                {picksInDropdown ? null : (
                  <span className="font-mono text-[10.5px] text-faint">
                    Credential / route
                  </span>
                )}
                {unpickedLogin !== undefined || sourceCount > 1 || holdsNoRoute || keepsSelfHostedRoute ||
                ((offersNativeRoute || byokRoutes.length > 0) &&
                  (gatewayModel ||
                    selfHostedTarget ||
                    routeChoices.length > 1 ||
                    byokRoutes.length > 0 ||
                    choiceMissing ||
                    currentCredentialGone)) ? (
                  <>
                    {picksInDropdown ? null : (
                    <>
                        <label
                          htmlFor={`target-${index}-route`}
                          className="sr-only"
                        >
                          {target.harness} route
                        </label>
                        <select
                          id={`target-${index}-route`}
                          aria-label={`${target.harness} route`}
                          className="h-7 min-w-0 max-w-full rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted"
                          // A switch disables every card's route select until its reads land; card and
                          // model edits stay enabled, and the switch applies to the cards as they are then.
                          disabled={switchingCredential}
                          value={routeValue}
                          onChange={(event) => pickRoute(event.target.value)}
                        >
                          {needsOwnRoute ? (
                            <option value={routeValue} disabled>
                              choose your API key or sign-in…
                            </option>
                          ) : null}
                          {holdsNoRoute || (routeChoices.length > 0 && (currentCredentialGone || choiceMissing)) ? (
                            <option value="credential" disabled>
                              choose a credential…
                            </option>
                          ) : null}
                          {routeOptions.map((option) => (
                            <option key={option.value} value={option.value} disabled={Boolean(option.refusal)}>
                              {option.label}
                              {option.refusal ? ` (${option.refusal})` : ""}
                            </option>
                          ))}
                        </select>
                    </>
                    )}
                    {byokRoutes.filter((route) => route.catalog.reason || (route.catalog.freshness && route.catalog.freshness !== "fresh")).map((route) => (
                      <span key={`unavailable:${route.credentialId}`} role="status" className="font-mono text-[10px] text-err">
                        {byokRouteLabel(route)}: {catalogUnavailableReasonLabel(route.catalog.reason, route.provider) ?? "The catalog is unavailable."}
                        {route.catalog.reason === "provider_unavailable" && credentialListings.get(route.credentialId)?.liveAccountCatalog !== true ? <> <Link href="/settings?section=credentials" className="inline-block rounded border border-accent bg-accent px-2 py-1 text-accent-fg">Refresh models in Settings</Link></> : null}
                      </span>
                    ))}
                  </>
                ) : null}
                {ownRoutesOnly && !target.credentialId && routeChoices.length === 0 && byokRoutes.length === 0 ? (
                  <span className="font-mono text-[11px] text-muted">
                    No API key or sign-in for {target.harness} yet.{" "}
                    <Link href="/settings" className="text-accent hover:underline">Add one in Settings</Link>.
                  </span>
                ) : null}
                {target.credentialId ? (
                  <span
                    className="font-mono text-[9px] text-faint"
                    title={`Credential ${target.credentialId}`}
                  >
                    {chosenCredential ? `${chosenCredential.label} · ` : ""}
                    {chosenCredential?.kind === "api_proxy" ? KIND_LABEL[chosenCredential.kind] : `${target.credentialSource ?? ""} credential`}
                  </span>
                ) : null}
              </div>
              <fieldset data-launch-step="model" className="grid min-w-0 gap-1" disabled={targetLocked}>
                {picksInDropdown ? null : (
                  <span className="font-mono text-[10.5px] text-faint">
                    Model
                  </span>
                )}
                {picksInDropdown ? (
                  <>
                    {selectedModel ? <ModelCapabilities model={selectedModel} /> : null}
                    <LaunchOptionControls
                      part="rest"
                      agent={agent}
                      target={target}
                      model={selectedModel}
                      onChange={changeTarget}
                    />
                  </>
                ) : null}
                {!picksInDropdown && (targetLocked ? (
                  <>
                    <p className="font-mono text-[12px] text-text">{target.providerModelId}</p>
                    <LaunchOptionControls agent={agent} target={target} model={selectedModel} onChange={onLockedOption} />
                  </>
                ) : searchesOpenRouter &&
                (models ||
                  gatewayModels ||
                  agent.modelCatalog.choices.length > 0 ||
                  Boolean(gatewayChoices?.length) ||
                  gatewayModel ||
                  hasOwnKeyRoute ||
                  agent.selfHostedModels) ? (
                  <>
                    <OpenRouterModelCombobox
                      id={`target-${index}-model`}
                      label={`${target.harness} model`}
                      agent={agent}
                      value={target.providerModelId ?? ""}
                      credentialId={target.credentialId}
                      disabled={nothingSelectable}
                      endpoints={endpoints}
                      source={pickerSource}
                      devUserId={devUserId}
                      credentialListings={credentialListings}
                      searchOnDemand={onDemandReads}
                      notOffered={
                        !suggested && (
                          ownKeyRouteLacksModel(agent, target.providerModelId, target.credentialId) ||
                          gatewayPickNotOffered(agent, target.providerModelId, target.gateway, target.credentialId))
                      }
                      onSelect={(option: OpenRouterModelOption) => {
                        // A pick beyond the embedded page keeps its tiers here
                        // so catalog-bound controls still render (Devin, PR 388).
                        if (!option.credentialId) {
                          setLiveModels((current) => ({
                            ...current,
                            [option.providerModelId]: liveModelFromOption(option),
                          }));
                        }
                        onTargetsChange(
                          targets.map((item, itemIndex) =>
                            itemIndex === index
                              ? targetForSelectedOption(agent, item, option)
                              : item,
                          ),
                        );
                      }}
                    />
                    {selectedModel ? <ModelCapabilities model={selectedModel} /> : null}
                    <LaunchOptionControls
                      agent={agent}
                      target={target}
                      model={selectedModel}
                      onChange={(next) =>
                        onTargetsChange(
                          targets.map((item, itemIndex) =>
                            itemIndex === index ? next : item,
                          ),
                        )
                      }
                    />
                  </>
                ) : models || gatewayModels ? (
                  <>
                    <label
                      htmlFor={`target-${index}-model`}
                      className="sr-only"
                    >
                      {target.harness} model
                    </label>
                    <select
                      id={`target-${index}-model`}
                      aria-label={`${target.harness} model`}
                      className="h-7 min-w-0 max-w-[min(430px,100%)] rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted disabled:opacity-50"
                      value={target.providerModelId ?? ""}
                      disabled={nothingSelectable}
                      onChange={(event) =>
                        onTargetsChange(
                          targets.map((item, itemIndex) =>
                            itemIndex === index
                              ? targetForModel(agent, item, event.target.value)
                              : item,
                          ),
                        )
                      }
                    >
                      {!target.providerModelId ? (
                        <option value="" disabled>
                          choose a model…
                        </option>
                      ) : null}
                      {unlistedPick}
                      {showNativeRows
                        ? models?.map((model) => (
                            <option
                              key={model.providerModelId}
                              value={model.providerModelId}
                              disabled={!model.available}
                              title={modelUnavailableReason(model, agent)}
                            >
                              {modelLabel(model, agent, target, routeValue === "unpicked")}
                            </option>
                          ))
                        : null}
                      {showOwnerKeysRows
                        ? gatewayModels?.map((model) => (
                            <option
                              key={`gateway-${model.providerModelId}`}
                              value={model.providerModelId}
                              disabled={!model.available}
                              title={modelUnavailableReason(model, agent)}
                            >
                              {modelLabel(model, agent, target)} —{" "}
                              {ownerKeysRouteLabel(agent, model.providerModelId)}
                            </option>
                          ))
                        : null}
                      {showOwnerKeysRows
                        ? gatewayChoices?.map((choice) => (
                            <option key={`gateway-${choice}`} value={choice}>
                              {choice} — {ownerKeysRouteLabel(agent, choice)}
                            </option>
                          ))
                        : null}
                      {showOwnerKeysRows && gatewayModel && !gatewayModelIsListed ? (
                        <option value={gatewayModel}>
                          {gatewayModel} — {ownerKeysRouteLabel(agent, gatewayModel)}
                        </option>
                      ) : null}
                      {selfHostedOnly === "" ? null : (
                        <SelfHostedOptions agent={agent} endpoints={endpoints} sourceKey={selfHostedOnly} />
                      )}
                    </select>
                    {selectedModel ? <ModelCapabilities model={selectedModel} /> : null}
                    <LaunchOptionControls
                      agent={agent}
                      target={target}
                      model={selectedModel}
                      onChange={(next) =>
                        onTargetsChange(
                          targets.map((item, itemIndex) =>
                            itemIndex === index ? next : item,
                          ),
                        )
                      }
                    />
                  </>
                ) : agent.modelCatalog.choices.length > 0 ||
                  Boolean(gatewayChoices?.length) ||
                  gatewayModel ||
                  agent.selfHostedModels ? (
                  <>
                    <label
                      htmlFor={`target-${index}-model`}
                      className="sr-only"
                    >
                      {target.harness} model
                    </label>
                    <select
                      id={`target-${index}-model`}
                      aria-label={`${target.harness} model`}
                      className="h-7 min-w-0 max-w-[min(330px,100%)] rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted"
                      value={target.providerModelId ?? ""}
                      onChange={(event) =>
                        onTargetsChange(
                          targets.map((item, itemIndex) =>
                            itemIndex === index
                              ? targetForModel(agent, item, event.target.value)
                              : item,
                          ),
                        )
                      }
                    >
                      {!target.providerModelId ? (
                        <option value="" disabled>
                          choose a model…
                        </option>
                      ) : null}
                      {unlistedPick}
                      {showNativeRows
                        ? agent.modelCatalog.choices.map((choice) => (
                            <option key={choice} value={choice}>
                              {choice}
                            </option>
                          ))
                        : null}
                      {showOwnerKeysRows
                        ? gatewayChoices?.map((choice) => (
                            <option key={`gateway-${choice}`} value={choice}>
                              {choice} — {ownerKeysRouteLabel(agent, choice)}
                            </option>
                          ))
                        : null}
                      {showOwnerKeysRows && gatewayModel && !gatewayModelIsListed ? (
                        <option value={gatewayModel}>
                          {gatewayModel} — {ownerKeysRouteLabel(agent, gatewayModel)}
                        </option>
                      ) : null}
                      {selfHostedOnly === "" ? null : (
                        <SelfHostedOptions agent={agent} endpoints={endpoints} sourceKey={selfHostedOnly} />
                      )}
                    </select>
                    <LaunchOptionControls
                      agent={agent}
                      target={target}
                      model={selfHostedTarget ? selectedModel : undefined}
                      onChange={(next) =>
                        onTargetsChange(
                          targets.map((item, itemIndex) =>
                            itemIndex === index ? next : item,
                          ),
                        )
                      }
                    />
                  </>
                ) : target.providerModelId && (suggested || unpickedLogin !== undefined) ? (
                  <>
                    <p className="font-mono text-[12px] text-text">{target.providerModelId}</p>
                    <LaunchOptionControls agent={agent} target={target} onChange={(next) =>
                      onTargetsChange(targets.map((item, itemIndex) => itemIndex === index ? next : item))} />
                  </>
                ) : null)}
              </fieldset>
              {offerCompaction && !ownRoutesOnly && offersCompaction(agent, target) ? (
                <label
                  data-launch-step="compaction"
                  className="flex items-center gap-2 font-mono text-[10.5px] text-faint"
                  title="Off by default. On, the agent's own setting compacts its history at 90% of this model's context window."
                >
                  <input
                    type="checkbox"
                    aria-label={`${target.harness} compaction`}
                    checked={target.compaction === true}
                    onChange={(event) =>
                      onTargetsChange(
                        // The launch sends one choice per harness, so its cards move together.
                        targets.map((item) =>
                          item.harness === target.harness
                            ? withCompaction(item, event.target.checked)
                            : item,
                        ),
                      )
                    }
                  />
                  Compact before the context window fills
                </label>
              ) : null}
              {selfHostedTarget && endpoints && onSetModelSampling
                ? (() => {
                    const found = findSelfHostedModel(
                      endpoints,
                      target.providerModelId,
                    );
                    if (!found?.model.samplingFields?.length || (found.model.loadOptions && onLoadStudioModel && onUnloadStudioModel && onLoadStudioProgress && onStudioLoadSettled)) return null;
                    return (
                      <div
                        data-launch-step="model-sampling"
                        className="grid min-w-0 gap-1"
                      >
                        <ModelSamplingForm
                          key={`${found.endpointId}:${found.model.gatewayAlias}`}
                          endpointId={found.endpointId}
                          model={found.model}
                          onSave={onSetModelSampling}
                          onPendingChange={(pending, formId) =>
                            onModelSamplingPending?.(
                              found.model.gatewayAlias,
                              pending,
                              formId,
                            )
                          }
                        />
                      </div>
                    );
                  })()
                : null}
              {/* Studio settings belong to the owned endpoint model. The roster can
                  replace its alias before the settings action returns. */}
              {endpoints &&
              onLoadStudioModel &&
              onUnloadStudioModel &&
              onLoadStudioProgress &&
              onStudioLoadSettled
                ? (() => {
                    const found = target.providerModelId ? studioModels.get(target.providerModelId) : undefined;
                    if (!found || targets.slice(0, index).some((previous) =>
                      previous.providerModelId === found.model.gatewayAlias)) return null;
                    return (
                      <div
                        data-launch-step="studio-load"
                        className="grid min-w-0 gap-1"
                      >
                        {/* Studio settings use awaited presubmit saves, not the sampling pending gate.
                            Untouched unknown load fields remain eligible for worker auto-load. */}
                        {onSetModelSampling ? <ModelSettingsForm
                          key={`${found.endpointId}:${found.model.modelId}`}
                          endpointId={found.endpointId} model={found.model}
                          onSave={onSetModelSampling}
                          onSaveReady={(save) => onModelSettingsReady?.({endpointId: found.endpointId, gatewayAlias: found.model.gatewayAlias}, save)}
                          onLoad={onLoadStudioModel} onUnload={onUnloadStudioModel}
                          onLoadProgress={onLoadStudioProgress}
                          onLoaded={() => onStudioLoadSettled(found.endpointId, found.model)}
                          onActiveChange={(active) => onStudioLoadActive?.(found.model.gatewayAlias, active)}
                        /> : (
                        <StudioLoadForm
                          key={`${found.endpointId}:${found.model.modelId}`}
                          endpointId={found.endpointId}
                          model={found.model}
                          onLoad={onLoadStudioModel}
                          onUnload={onUnloadStudioModel}
                          onLoadProgress={onLoadStudioProgress}
                          onLoaded={() => onStudioLoadSettled(found.endpointId, found.model)}
                          onActiveChange={(active) =>
                            onStudioLoadActive?.(found.model.gatewayAlias, active)
                          }
                        />
                        )}
                      </div>
                    );
                  })()
                : null}
              {/*
                Every target is removable, the last one included. A target the
                host derived rather than the contributor picked is otherwise
                unclearable, and an empty list is a valid pre-submit state —
                the run action refuses it with its own reason.
              */}
              {targetLocked || suggested ? null : (
                <button
                  type="button"
                  className="font-mono text-[10px] text-faint hover:text-err"
                  aria-label={`Remove ${target.harness} target`}
                  // An own-key pick finds its card by index after its read, so a removal would drop it (#1784).
                  disabled={switchingCredential}
                  onClick={() =>
                    onTargetsChange(
                      targets.filter((_item, itemIndex) => itemIndex !== index),
                    )
                  }
                >
                  remove
                </button>
              )}
              {shownReason ? (
                <span role="status" className="font-mono text-[10px] text-warn">
                  {shownReason}
                </span>
              ) : null}
              {listedElsewhere ? (
                <span className="font-mono text-[10px] text-faint">
                  {`models listed at ${target.harness} ${listedElsewhere}`}
                </span>
              ) : null}
            </li>
          );
        })}
      </ol>
  );

  const cardPick = cardPicks[0];
  const loadingModels = harnessLoading ? `loading ${loadingHarnesses.join(", ")} models…` : null;
  const loadingAgents = isLoading ? "loading harnesses…" : loadingModels;

  return (
    <fieldset
      className="grid min-w-0 justify-items-start gap-2"
      aria-label="Ordered run targets"
      disabled={isLoading}
    >
      <legend className="sr-only">Ordered run targets</legend>
      {targetLocked ? refusalAlert : null}
      {!targetLocked ? (
        <div data-launch-step="harness" className="grid gap-1">
          <label
            htmlFor={harnessId}
            className="font-mono text-[10.5px] text-faint"
          >
            Harness
          </label>
          <select
            id={harnessId}
            aria-label="Harness"
            className="h-7 max-w-[280px] rounded-sm border border-[var(--field-border)] bg-elev px-2 font-mono text-xs text-muted disabled:opacity-50"
            // A card in the drop-down form names its harness only here, so the box shows a pick as it loads.
            value={atCap && !(picksInDropdown && pendingHarness) ? (targets[targets.length - 1]?.harness ?? "") : pendingHarness}
            onChange={(event) => {
              if (event.target.value) void pickHarness(event.target.value);
            }}
            disabled={isLoading || (agents.length === 0 && unreadable.length === 0)}
          >
            <option value="">
              {loadingAgents ?? (targets.length > 0 && !atCap ? "add another harness…" : "add harness…")}
            </option>
            {addable.map(({ agent, reason }) => (
              <option
                key={agent.name}
                value={agent.name}
                disabled={Boolean(reason)}
                title={reason}
              >
                {agent.name}
                {/* The drop-down form has no compatibility list to give the full reason. */}
                {reason && ` — ${agent.state === "unavailable" && !picksInDropdown ? "unavailable" : reason}`}
              </option>
            ))}
            {picksInDropdown && !isLoading && targets[0] && !addable.some(({ agent }) => agent.name === targets[0]!.harness) ? (
              // A saved harness the list lacks is named only here.
              <option value={targets[0].harness} disabled>
                {targets[0].harness} — {unreadable.some((row) => row.name === targets[0]!.harness) ? "unreadable" : "not offered"}
              </option>
            ) : null}
            {unreadable.map((row) => (
              <option
                key={`unreadable:${row.name}`}
                value={`unreadable:${row.name}`}
                disabled
                title={row.error}
              >
                {row.name} — roster row unreadable: {row.error}
              </option>
            ))}
          </select>
          {loadingModels ? (
            <p role="status" className="font-mono text-[10.5px] text-faint">
              {loadingModels}
            </p>
          ) : null}
          {refusalAlert}
        </div>
      ) : null}
      {picksInDropdown && cardPick ? (
        <>
          {cardPick.route}
          <div className="grid w-full min-w-0 gap-1">
            <span className="font-mono text-[10.5px] text-faint">Model</span>
            <AgentDropdown
              summary={cardPick.summary}
              names={{ held: "Model", searched: "models" }}
              disabled={isLoading || harnessLoading || !cardPick.list}
              beside={cardPick.beside}
            >
              {cardPick.list}
            </AgentDropdown>
          </div>
        </>
      ) : null}
      {!atCap && !targetLocked && !picksInDropdown && addable.length > 0 ? (
        <details className="max-w-full font-mono text-[10px] text-faint">
          <summary className="cursor-pointer">Harness compatibility</summary>
          <ul className="mt-1 grid gap-1">
            {addable.map(({ agent, reason }) => (
              <li key={agent.name}>{harnessOptionLabel(agent, reason)}</li>
            ))}
          </ul>
        </details>
      ) : null}
      {cardList}
    </fieldset>
  );
}
