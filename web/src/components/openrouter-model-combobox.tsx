"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { DropdownRow, useDropdownList } from "@/components/agent-dropdown";

import type { AgentCatalogModel, AgentRosterEntry, ModelEndpoint } from "@/contracts";
import {
  fetchOpenRouterModelSearch,
  type CredentialModelListing,
  type OpenRouterModelSearchResult,
} from "@/data/client";
import { providerLabel } from "@/lib/credential-catalog";
import {
  OWNER_KEYS_PROVIDER,
  catalogUnavailableReasonLabel,
  currentListing,
  gatewayModelId,
  isByokRoute,
  ownerKeysProviderLabel,
} from "@/lib/harness-routing";
import { modelTokenPriceLabel } from "@/lib/model-pricing";
import {
  catalogModelToOption,
  byokModelOptionsWithListings,
  directModelOptions,
  idOnlyOption,
  mergeModelOptions,
  modelOptionIds,
  modelOptionKey,
  ownerKeysModelOptions,
  rankAndFilterModelOptions,
  type ModelRoute,
  type OpenRouterModelOption,
} from "@/lib/model-search";
import { probeReasonLabel, selfHostedSource, selfHostedSourceLabel } from "@/lib/self-hosted";
import { cn } from "@/lib/utils";

const PAGE_SIZE = 20;

export type SearchOpenRouterModels = (
  params: {
    q?: string;
    freeOnly?: boolean;
    limit?: number;
    offset?: number;
  },
  signal?: AbortSignal,
) => Promise<OpenRouterModelSearchResult>;

/** Overridable in tests, like `searchModels` -- the real transport fetches
 *  one credential's own account catalog (ticket 424). */
export type LoadCredentialModels = (
  credentialId: string,
  signal?: AbortSignal,
) => Promise<CredentialModelListing>;

const EMPTY_LISTINGS: ReadonlyMap<string, CredentialModelListing> = new Map();

/** Routes read as provider and key ("OpenRouter · owner's key"), never as
 *  the LiteLLM orchestration behind them (principal, 2026-09-16). */
function routeLabel(
  route: ModelRoute,
  agent: AgentRosterEntry,
  option: OpenRouterModelOption | undefined,
  endpoints: readonly ModelEndpoint[] | undefined,
): string {
  if (route === "owner_keys") {
    if (option?.selfHosted) return selfHostedSourceLabel(endpoints, option.providerModelId);
    return ownerKeysProviderLabel(option?.provider);
  }
  if (route === "byo_api_key") {
    const key = option?.credentialLabel ?? "Your API key";
    return option?.credentialProvider
      ? `${providerLabel(option.credentialProvider)} · ${key}`
      : key;
  }
  return agent.credentialProvider ? `Direct ${providerLabel(agent.credentialProvider)}` : "Native provider";
}

interface RowGroup {
  readonly key: string;
  readonly label: string;
  /** Self-hosted servers, then the caller's own keys, then provider catalogs. */
  readonly rank: 0 | 1 | 2;
}

function rowGroup(
  option: OpenRouterModelOption,
  agent: AgentRosterEntry,
  endpoints: readonly ModelEndpoint[] | undefined,
): RowGroup {
  if (option.selfHosted) {
    const source = selfHostedSource(endpoints, option.providerModelId);
    return { key: `self-hosted:${source.key}`, label: source.label, rank: 0 };
  }
  if (option.credentialId) {
    const label = routeLabel("byo_api_key", agent, option, endpoints);
    return { key: `byok:${option.credentialId}`, label, rank: 1 };
  }
  const provider =
    option.provider ??
    (option.routes.includes("direct") ? agent.credentialProvider : undefined);
  return {
    key: `provider:${provider ?? ""}`,
    label: provider ? providerLabel(provider) : "Owner's key",
    rank: 2,
  };
}

/** Rank, then label, then key: two credentials sharing a label still form
 *  two contiguous groups (Codex, PR 412). */
function compareGroups(left: RowGroup, right: RowGroup): number {
  return (
    left.rank - right.rank ||
    left.label.localeCompare(right.label) ||
    left.key.localeCompare(right.key)
  );
}

function optionSummary(option: OpenRouterModelOption, agent: AgentRosterEntry): string {
  const tier = option.isFree === undefined ? "" : option.isFree ? "Free" : "Paid";
  const price = option.price
    ? modelTokenPriceLabel(option.price)
    : option.routes.length === 1 && option.routes[0] === "direct" && agent.satisfyingCredentialSource === "byo_api_key"
      ? "metered by the provider"
      : "pricing unavailable";
  const context = option.contextLength
    ? `${option.contextLength.toLocaleString()} context`
    : "";
  return [tier, price, context].filter(Boolean).join(" · ");
}

function optionAccessibleName(
  option: OpenRouterModelOption,
  agent: AgentRosterEntry,
  endpoints: readonly ModelEndpoint[] | undefined,
): string {
  const summary = optionSummary(option, agent);
  const routes = option.routes
    .map((route) => routeLabel(route, agent, option, endpoints))
    .join(" + ");
  const reason = !option.available ? ` — ${option.availabilityReason ?? "unavailable"}` : "";
  return `${option.displayName} (${option.providerModelId})${summary ? ` — ${summary}` : ""} — ${routes}${reason}`;
}

/** The caller's own credential as a picker source (Codex P1, PR 413 r4). */
export const DIRECT_SOURCE = "direct";

export interface OpenRouterModelComboboxProps {
  readonly id: string;
  readonly label: string;
  readonly agent: AgentRosterEntry;
  readonly value: string;
  readonly credentialId?: string;
  readonly disabled?: boolean;
  /** Names each self-hosted row's server ("Unsloth Studio · <endpoint>");
   *  omitted, those rows group under a plain "Self-hosted". */
  readonly endpoints?: readonly ModelEndpoint[];
  /** A group key from the route dropdown ("provider:openrouter", "byok:<credential>",
   *  "self-hosted:endpoint:<id>", DIRECT_SOURCE); null shows every source. */
  readonly source?: string | null;
  /** Hands back the full option, not just its id -- a live-only pick
   *  carries its own routes into target construction (ticket 169 §2). */
  readonly onSelect: (option: OpenRouterModelOption) => void;
  /** Enables the live search endpoint (ticket 169) once a caller identity is
   *  known; omitted, the picker searches only the already-fetched catalog. */
  readonly devUserId?: string;
  /** Overrides the search transport -- tests inject a controlled fake here. */
  readonly searchModels?: SearchOpenRouterModels;
  /** Per-credential priced listings the selector fetched once per credential
   *  (ticket 424, Codex r1): shared across every target's combobox. */
  readonly credentialListings?: ReadonlyMap<string, CredentialModelListing>;
  readonly debounceMs?: number;
  /** A stored card opens on its embedded list: the live search waits for a query, Free only or Show more. */
  readonly searchOnDemand?: boolean;
  /** The picked key does not list `value`, which the card keeps for Run to name (PR 2688 r3). */
  readonly notOffered?: boolean;
}

function SelectedModelName({ value, currentName }: {
  value: string;
  currentName?: string;
}) {
  const [lastKnownName, setLastKnownName] = useState(currentName);
  if (currentName !== undefined && currentName !== lastKnownName) {
    setLastKnownName(currentName);
  }
  const displayName = currentName ?? lastKnownName ?? value;
  return (
    <>
      <span className="break-words font-semibold text-text">{displayName}</span>
      {displayName !== value ? <span className="break-all text-muted">{value}</span> : null}
    </>
  );
}

export function OpenRouterModelCombobox({
  id,
  label,
  agent,
  value,
  credentialId,
  disabled = false,
  endpoints,
  source = null,
  onSelect,
  devUserId,
  searchModels,
  credentialListings,
  debounceMs = 250,
  searchOnDemand = false,
  notOffered = false,
}: OpenRouterModelComboboxProps) {
  const listboxId = `${id}-listbox`;
  const fetcher = useMemo<SearchOpenRouterModels | undefined>(
    () =>
      searchModels ??
      (devUserId
        ? (params, signal) => fetchOpenRouterModelSearch(params, signal)
        : undefined),
    [searchModels, devUserId],
  );
  const byokListings = credentialListings ?? EMPTY_LISTINGS;

  // A fully local, always-browsable filter: never mirrors `value`, so it
  // never starts pre-filtered to just the selected row (ticket 169 §5).
  const [ownQuery, setQuery] = useState("");
  // Inside a drop-down the search box and the selection are the drop-down's.
  const host = useDropdownList();
  const hosted = host !== null;
  const hostQuery = host?.query;
  const query = hostQuery ?? ownQuery;
  // Keyed by source like activeRow: switching sources resets it, while a transient outage on the same source keeps it.
  const [freeOnlyBySource, setFreeOnlyBySource] = useState<{ source: string | null; checked: boolean }>({
    source,
    checked: false,
  });
  if (freeOnlyBySource.source !== source) {
    setFreeOnlyBySource({ source, checked: false });
  }
  const freeOnlyRequested = freeOnlyBySource.source === source && freeOnlyBySource.checked;
  const setFreeOnly = useCallback(
    (checked: boolean) => setFreeOnlyBySource({ source, checked }),
    [source],
  );
  // The active row is keyed by source: a new source is a new list and starts
  // over, with no effect writing state back (Codex P2, PR 413 r7).
  const [activeRow, setActiveRow] = useState<{ source: string | null; index: number }>({
    source,
    index: 0,
  });
  const active = activeRow.source === source ? activeRow.index : 0;
  const setActive = useCallback(
    (next: number | ((current: number) => number)) =>
      setActiveRow((state) => {
        const current = state.source === source ? state.index : 0;
        return { source, index: typeof next === "function" ? next(current) : next };
      }),
    [source],
  );
  // The current query's accumulated pages (ticket 169 §3): replaced on a
  // new query/filter, appended to by "Show more".
  const [liveItems, setLiveItems] = useState<readonly AgentCatalogModel[]>([]);
  // The query+freeOnly `liveItems` was actually fetched for (PR 236, Codex
  // P2) -- lets "Show more" tell a landed page from one still in flight.
  const [liveItemsKey, setLiveItemsKey] = useState("");
  const [liveResult, setLiveResult] =
    useState<OpenRouterModelSearchResult | null>(null);
  const [liveError, setLiveError] = useState(false);
  const [isLoadingMore, setIsLoadingMore] = useState(false);
  // A failed "Show more" page, distinct from `liveError` (PR 236, Codex P2,
  // PRRT_kwDOT8sw5c6fmsff): never discards already-loaded live items.
  const [loadMoreError, setLoadMoreError] = useState(false);
  // Review finding declined (STA-866): `searchAsked` is not reset per agent, as the typed `query`
  // is not; a failed search does reset it, so Show more asks again.
  const [searchAsked, setSearchAsked] = useState(!searchOnDemand || Boolean(hostQuery));
  // Searching starts true whenever a live transport exists, false on demand: render-time
  // state, not a setState in the effect, says so from the very first run.
  const [isSearching, setIsSearching] = useState(
    () => Boolean(fetcher) && (!searchOnDemand || Boolean(hostQuery)),
  );
  const [focusNonce, setFocusNonce] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const requestId = useRef(0);

  // 193: a gateway-only row's live page overlays as "owner_keys", never
  // mislabeled "direct"; only a native OpenRouter credential path is direct.
  const liveRoute: ModelRoute =
    agent.credentialProvider === "openrouter" ? "direct" : "owner_keys";
  // A dual-route agent's live rows ride both routes; the wildcard accepts any id.
  const liveRoutes = useMemo<readonly ModelRoute[]>(
    () =>
      liveRoute === "direct" && agent.gatewayModels ? ["direct", "owner_keys"] : [liveRoute],
    [liveRoute, agent.gatewayModels],
  );

  // Every loaded live page is an overlay merged onto the embedded catalog,
  // never a replacement -- a live-only pick still shows up (ticket 169 §2).
  const directOptions = useMemo(() => {
    const embedded = directModelOptions(agent);
    if (!fetcher || liveError) return embedded;
    // A live "stale" or "unavailable" response outranks an embedded snapshot
    // (PR 236, Codex P2), but only for the route the verdict is about (193).
    if (liveResult?.freshness === "unavailable" || liveResult?.freshness === "stale") {
      if (liveRoute !== "direct") return embedded;
      return embedded.map((option) => ({
        ...option,
        available: false,
        availabilityReason: liveResult.reason ?? option.availabilityReason,
        availabilityReasonFromLive: Boolean(liveResult.reason),
      }));
    }
    const overlay = liveItems.map((model) => ({
      ...catalogModelToOption(model, liveRoute, liveResult?.freshness),
      routes: [...liveRoutes],
    }));
    return mergeModelOptions(embedded, overlay);
  }, [fetcher, liveItems, liveError, liveResult, agent, liveRoute, liveRoutes]);

  const independentOwnerKeysRegistrations = useMemo(
    () =>
      new Set(
        (agent.gatewayModels?.models ?? [])
          .filter((model) => model.provider !== OWNER_KEYS_PROVIDER)
          .map((model) => model.providerModelId),
      ),
    [agent.gatewayModels],
  );

  const merged = useMemo(() => {
    const base = mergeModelOptions(
      directOptions,
      ownerKeysModelOptions(agent),
      byokModelOptionsWithListings(agent, byokListings).map((option) =>
        option.credentialId === credentialId && value && modelOptionIds(option).includes(value)
          ? { ...option, providerModelId: value }
          : option,
      ),
    );
    if (liveResult?.freshness !== "unavailable" && liveResult?.freshness !== "stale") {
      return base;
    }
    // 193: a platform verdict disables embedded platform rows, except the
    // retained smoke model, whose proof is the route's, not the live list's.
    if (liveRoute === "owner_keys") {
      const smoke = gatewayModelId(agent);
      return base.map((option) =>
        option.routes.includes("owner_keys") &&
        option.providerModelId !== smoke &&
        !independentOwnerKeysRegistrations.has(option.providerModelId)
          ? {
              ...option,
              available: false,
              availabilityReason: liveResult.reason ?? option.availabilityReason,
              availabilityReasonFromLive: Boolean(liveResult.reason),
            }
          : option,
      );
    }
    // A live-reported stale or unavailable direct route never survives in a
    // route badge or a launch target (PR 236, Codex P2) -- platform still can.
    return base.map((option) =>
      option.routes.includes("direct") && option.routes.includes("owner_keys")
        ? { ...option, routes: option.routes.filter((route) => route !== "direct") }
        : option,
    );
  }, [
    directOptions,
    agent,
    byokListings,
    credentialId,
    value,
    independentOwnerKeysRegistrations,
    liveResult,
    liveRoute,
  ]);

  const rawSelfHostedOptions = useMemo<readonly OpenRouterModelOption[]>(() => {
    const models = agent.selfHostedModels?.models ?? [];
    // A self-hosted alias always runs through the platform gateway
    // (targetForSelectedOption), so it carries that real route, not none.
    return models.map((model) => ({
      selfHosted: true,
      providerModelId: model.providerModelId,
      displayName: model.displayName,
      isFree: model.isFree,
      price: model.price,
      contextLength: model.contextLength,
      available: model.available,
      ...(model.availabilityReason
        ? { availabilityReason: model.availabilityReason }
        : {}),
      routes: ["owner_keys"] as ModelRoute[],
    }));
  }, [agent.selfHostedModels]);

  // Sources come from the unfiltered catalog so the dropdown's choice survives
  // a no-match query; only a source gone from the roster falls back to all.
  const catalogGroups: RowGroup[] = [];
  for (const group of [...rawSelfHostedOptions, ...merged]
    .map((option) => rowGroup(option, agent, endpoints))
    .sort(compareGroups)) {
    if (!catalogGroups.some((known) => known.key === group.key)) catalogGroups.push(group);
  }
  const labelUses = new Map<string, number>();
  for (const group of catalogGroups) labelUses.set(group.label, (labelUses.get(group.label) ?? 0) + 1);
  // Two sources may share a label (editable endpoint and credential labels);
  // the key's identity tail keeps their chips and headings distinct (Codex P2).
  const displayLabel = (group: RowGroup): string =>
    (labelUses.get(group.label) ?? 0) > 1
      ? `${group.label} · ${group.key.split(":").at(-1)?.slice(0, 8) ?? ""}`
      : group.label;
  // Sources come from the roster, not the post-verdict rows, so an outage
  // empties a source instead of dropping it (Codex P1, PR 413 r4/r8/r10).
  const offersDirect =
    directOptions.length > 0 ||
    Boolean(agent.satisfyingCredentialId) ||
    (agent.credentialChoices?.length ?? 0) > 0;
  if (offersDirect) {
    catalogGroups.push({ key: DIRECT_SOURCE, label: routeLabel("direct", agent, undefined, endpoints), rank: 2 });
  }
  for (const gatewayModel of agent.gatewayModels?.models ?? []) {
    const provider = gatewayModel.provider ?? OWNER_KEYS_PROVIDER;
    const key = `provider:${provider}`;
    if (catalogGroups.some((group) => group.key === key)) continue;
    catalogGroups.push({ key, label: providerLabel(provider), rank: 2 });
  }
  for (const route of agent.modelRoutes ?? []) {
    if (!isByokRoute(route)) continue;
    const key = `byok:${route.credentialId}`;
    if (catalogGroups.some((group) => group.key === key)) continue;
    const credentialLabel = route.credentialLabel ?? "Your API key";
    catalogGroups.push({
      key,
      label: route.provider ? `${providerLabel(route.provider)} · ${credentialLabel}` : credentialLabel,
      rank: 1,
    });
  }
  function rowMatchesSource(option: OpenRouterModelOption, key: string): boolean {
    if (key === DIRECT_SOURCE) {
      return !option.selfHosted && !option.credentialId && option.routes.includes("direct");
    }
    if (rowGroup(option, agent, endpoints).key !== key) return false;
    return !key.startsWith("provider:") || option.routes.includes("owner_keys");
  }
  const activeSource = catalogGroups.some((group) => group.key === source) ? source : null;
  const activeGroup = catalogGroups.find((group) => group.key === activeSource);
  // The group the catalog total speaks for: a live transport always searches
  // OpenRouter; without one it is the agent's own embedded catalog (Codex, PR 413 r12).
  const catalogGroupKey = `provider:${fetcher ? OWNER_KEYS_PROVIDER : (agent.credentialProvider ?? "")}`;
  const catalogSourceActive =
    activeSource === null ||
    activeSource === catalogGroupKey ||
    (activeSource === DIRECT_SOURCE &&
      (!fetcher || agent.credentialProvider === OWNER_KEYS_PROVIDER));
  const unfilteredActive = activeSource
    ? [...rawSelfHostedOptions, ...merged].filter((option) => rowMatchesSource(option, activeSource))
    : [...rawSelfHostedOptions, ...merged];
  // Hide Free only on paid-only routes with no live OpenRouter search; apply only while offered.
  const offersFreeOnly =
    (catalogSourceActive && Boolean(fetcher)) ||
    unfilteredActive.some((option) => option.isFree === true);
  const freeOnly = offersFreeOnly && freeOnlyRequested;

  // Only a page that belongs to the query/filter on screen right now may be
  // extended (PR 236, Codex P2) -- a page still in flight is not that page.
  const currentLiveKey = `${query}|${freeOnly}`;
  const [lastLiveKey, setLastLiveKey] = useState(currentLiveKey);
  if (lastLiveKey !== currentLiveKey) {
    // Adjusting state during render (react.dev-sanctioned): a new search
    // invalidates any Show-more page it interrupted (PR 236, Codex P2).
    setLastLiveKey(currentLiveKey);
    if (isLoadingMore) setIsLoadingMore(false);
    if (loadMoreError) setLoadMoreError(false);
  }

  // The host's typing asks for the search as typing in the picker's own box does.
  const [heardQuery, setHeardQuery] = useState(hostQuery);
  if (heardQuery !== hostQuery) {
    setHeardQuery(hostQuery);
    setActive(0);
    if (hostQuery) {
      setSearchAsked(true);
      if (fetcher) setIsSearching(true);
    }
  }

  useEffect(() => {
    if (!fetcher || !searchAsked) return undefined;
    const requestGeneration = ++requestId.current;
    const requestKey = currentLiveKey;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      fetcher(
        { q: query || undefined, freeOnly, limit: PAGE_SIZE, offset: 0 },
        controller.signal,
      )
        .then((result) => {
          if (requestGeneration !== requestId.current) return;
          setLiveResult(result);
          setLiveItems(result.items);
          setLiveItemsKey(requestKey);
          setLiveError(false);
        })
        .catch(() => {
          if (requestGeneration !== requestId.current) return;
          setLiveError(true);
          // On demand, a failed search offers Show more again, which asks again.
          if (searchOnDemand) setSearchAsked(false);
        })
        .finally(() => {
          if (requestGeneration !== requestId.current) return;
          setIsSearching(false);
        });
    }, debounceMs);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [fetcher, searchAsked, searchOnDemand, query, freeOnly, debounceMs, currentLiveKey]);
  const liveItemsCurrent = liveItemsKey === currentLiveKey;

  const loadMore = useCallback(() => {
    if (!fetcher || isLoadingMore || !liveItemsCurrent) return;
    const requestGeneration = ++requestId.current;
    const requestKey = currentLiveKey;
    setIsLoadingMore(true);
    setLoadMoreError(false);
    fetcher({
      q: query || undefined,
      freeOnly,
      limit: PAGE_SIZE,
      offset: liveItems.length,
    })
      .then((result) => {
        if (requestGeneration !== requestId.current) return;
        setLiveResult(result);
        setLiveItems((previous) => [...previous, ...result.items]);
        setLiveItemsKey(requestKey);
      })
      .catch(() => {
        if (requestGeneration !== requestId.current) return;
        // A page failure keeps every already-loaded item (Codex P2,
        // PRRT_kwDOT8sw5c6fmsff) -- only `liveError` would discard them.
        setLoadMoreError(true);
      })
      .finally(() => {
        // Cleared unconditionally (PR 236, Codex P2): an invalidated
        // request must still release the button when it settles.
        setIsLoadingMore(false);
      });
  }, [fetcher, isLoadingMore, liveItemsCurrent, currentLiveKey, query, freeOnly, liveItems.length]);

  const ranked = useMemo(
    () => rankAndFilterModelOptions(merged, { query, freeOnly }),
    [merged, query, freeOnly],
  );
  const selfHostedOptions = useMemo(
    () => rankAndFilterModelOptions(rawSelfHostedOptions, { query, freeOnly }),
    [rawSelfHostedOptions, query, freeOnly],
  );
  const selfHostedFresh = Boolean(
    agent.selfHostedModels && agent.selfHostedModels.freshness !== "unavailable",
  );
  const selfHostedReason = agent.selfHostedModels?.reason;

  // The chosen target is always a row, pinned into whichever section it
  // actually belongs to, never a fake "direct" row (ticket 169 §3).
  const pinnedFromMerged = value
    ? merged.find(
        (option) =>
          option.providerModelId === value &&
          (credentialId
            ? option.credentialId === credentialId
            : option.credentialId === undefined),
      )
    : undefined;
  const namedKey = credentialId && agent.modelRoutes?.some((route) => route.credentialId === credentialId);
  const pinnedFromSelfHosted =
    !namedKey && !pinnedFromMerged && value
      ? rawSelfHostedOptions.find((option) => option.providerModelId === value)
      : undefined;
  // An id-only pin never bypasses a stale/unavailable live verdict
  // (PR 236, Greptile P1): it is shown, but not selectable.
  const liveDirectBlocked =
    liveResult?.freshness === "unavailable" || liveResult?.freshness === "stale";
  // A pin rebuilt from its id came from the live OpenRouter search, so it
  // keeps that provider for its group and badge (Codex, PR 412 r2).
  const livePin = (): OpenRouterModelOption => ({
    ...idOnlyOption(value, liveRoute),
    provider: OWNER_KEYS_PROVIDER,
  });
  /** The rebuilt pin as shown: unselectable, with the search's reason, while the live verdict blocks it. */
  const shownPin = (): OpenRouterModelOption => {
    if (!liveDirectBlocked) return livePin();
    return {
      ...livePin(),
      available: false,
      availabilityReason: liveResult?.reason,
      availabilityReasonFromLive: Boolean(liveResult?.reason),
    };
  };
  // Without a live search a drop-down holds no rebuilt pin: its kept row shows the pick.
  const pinnedOpenRouter =
    pinnedFromMerged ??
    (!namedKey && !pinnedFromSelfHosted && value && (!hosted || fetcher)
      ? shownPin()
      : undefined);
  const pinnedOpenRouterVisible = Boolean(
    pinnedOpenRouter &&
      ranked.some((option) => modelOptionKey(option) === modelOptionKey(pinnedOpenRouter)),
  );
  // A paid pin must not survive Free only just because it was selected
  // before the filter was checked (PR 236, Greptile P1).
  const openRouterRows =
    pinnedOpenRouter &&
    !pinnedOpenRouterVisible &&
    (!freeOnly || pinnedOpenRouter.isFree)
      ? [pinnedOpenRouter, ...ranked]
      : ranked;

  const pinnedSelfHostedVisible = Boolean(
    pinnedFromSelfHosted &&
      selfHostedOptions.some(
        (option) => option.providerModelId === pinnedFromSelfHosted.providerModelId,
      ),
  );
  const selfHostedRows =
    pinnedFromSelfHosted &&
    !pinnedSelfHostedVisible &&
    (!freeOnly || pinnedFromSelfHosted.isFree)
      ? [pinnedFromSelfHosted, ...selfHostedOptions]
      : selfHostedOptions;

  // One flat option list, stable-sorted into groups so keyboard indices stay
  // global: self-hosted servers, the caller's keys, then provider catalogs.
  const allRows = [...selfHostedRows, ...openRouterRows].sort((left, right) =>
    compareGroups(rowGroup(left, agent, endpoints), rowGroup(right, agent, endpoints)),
  );
  type Section = { group: RowGroup; rows: { option: OpenRouterModelOption; index: number }[] };
  function sectionize(list: readonly OpenRouterModelOption[]): Section[] {
    const out: Section[] = [];
    list.forEach((option, index) => {
      const group = rowGroup(option, agent, endpoints);
      const last = out.at(-1);
      if (last && last.group.key === group.key) last.rows.push({ option, index });
      else out.push({ group, rows: [{ option, index }] });
    });
    return out;
  }
  const rows = activeSource
    ? allRows.filter((option) => rowMatchesSource(option, activeSource))
    : allRows;
  const sections: Section[] = activeGroup
    ? rows.length > 0
      ? [{ group: activeGroup, rows: rows.map((option, index) => ({ option, index })) }]
      : []
    : sectionize(rows);
  const selectedOption = pinnedFromSelfHosted ?? pinnedFromMerged;
  /** True for the row holding the card's own pick. */
  const holdsPick = (option: OpenRouterModelOption) =>
    option.providerModelId === value &&
    (credentialId ? option.credentialId === credentialId : option.credentialId === undefined);
  // A drop-down shows no selection box, so a saved pick its list lacks stays as a row that cannot be retaken.
  const keptPick = hosted && value !== "" && !rows.some(holdsPick);
  // Rows kept only to show the current pick never count as matches
  // (Codex, PR 412: "OpenRouter · 3 of 2").
  const pinnedOnly = new Set<OpenRouterModelOption>(
    [
      pinnedOpenRouter && !pinnedOpenRouterVisible ? pinnedOpenRouter : undefined,
      pinnedFromSelfHosted && !pinnedSelfHostedVisible ? pinnedFromSelfHosted : undefined,
    ].filter((option): option is OpenRouterModelOption => option !== undefined),
  );
  // Derived, not stored: a shrinking result set must not leave `active`
  // pointing past the end without a render-time effect writing state back.
  const activeIndex = Math.min(active, Math.max(rows.length - 1, 0));

  // The focus restore reads `inputRef` only inside this effect -- never in a
  // click handler closure -- so a row click stays a plain state update.
  useEffect(() => {
    if (focusNonce > 0) inputRef.current?.focus();
  }, [focusNonce]);

  /** Takes a row: a drop-down closes, and the picker's own box is emptied and refocused. */
  function select(option: OpenRouterModelOption) {
    // In a drop-down, taking the row it marks changes nothing, as with a select. `holdsPick`
    // decides, so a row under another sign-in is taken (Codex, PR 4424).
    if (!host || !holdsPick(option)) onSelect(option);
    if (host) {
      host.close();
      return;
    }
    setQuery("");
    setFocusNonce((nonce) => nonce + 1);
  }

  /** Moves the highlight with the arrow keys; rows are not tab stops, so the row is scrolled to. */
  function moveActive(next: number) {
    setActive(next);
    document.getElementById(`${id}-option-${next}`)?.scrollIntoView?.({ block: "nearest" });
  }

  function selectableAt(index: number): boolean {
    const option = rows[index];
    if (!option) return false;
    return option.selfHosted ? selfHostedFresh && option.available : option.available;
  }

  // A BYOK source's freshness note is its own route's, never the platform
  // catalog's (ticket 424 finding 2): an equal model id can be fresh on one
  // and expired on the other.
  const activeByokRoute = activeSource?.startsWith("byok:")
    ? (agent.modelRoutes ?? []).find(
        (route) =>
          isByokRoute(route) && `byok:${route.credentialId}` === activeSource,
      )
    : undefined;
  // A live result speaks for itself once it exists: its own freshness and
  // reason, not the roster snapshot from before the search (ticket 169 §4).
  const haveLiveResult = Boolean(fetcher && liveResult && !liveError);
  const activeByokListing = activeByokRoute?.credentialId
    ? currentListing(activeByokRoute, byokListings.get(activeByokRoute.credentialId))
    : undefined;
  const effectiveFreshness = activeByokRoute
    ? (activeByokListing?.freshness ?? activeByokRoute.catalog.freshness)
    : haveLiveResult
      ? liveResult!.freshness
      : agent.modelCatalog.freshness;
  const effectiveReason = activeByokRoute
    ? (activeByokListing?.reason ?? activeByokRoute.catalog.reason)
    : haveLiveResult
      ? liveResult!.reason
      : agent.modelCatalog.reason;
  // An OpenRouter outage only speaks for the OpenRouter source (Codex P2, PR 413 r3);
  // a BYOK source's own unavailable verdict speaks only for itself.
  const liveUnavailable =
    (haveLiveResult && effectiveFreshness === "unavailable" && catalogSourceActive) ||
    (Boolean(activeByokRoute) && effectiveFreshness === "unavailable");
  const effectiveReasonLabel =
    catalogUnavailableReasonLabel(
      effectiveReason,
      activeByokRoute
        ? activeByokRoute.provider
        : haveLiveResult
          ? "openrouter"
          : agent.credentialProvider,
    ) ??
    effectiveReason;

  const matchTotal = haveLiveResult ? liveResult!.total : agent.modelCatalog.providerTotal;
  function groupCount(group: RowGroup, sectionRows: readonly { option: OpenRouterModelOption }[]): string {
    const shown = sectionRows.filter(({ option }) => !pinnedOnly.has(option)).length;
    const speaksForCatalog =
      group.key === catalogGroupKey || (group.key === DIRECT_SOURCE && catalogSourceActive);
    return speaksForCatalog && matchTotal !== undefined ? `${shown} of ${matchTotal}` : `${shown}`;
  }
  // "Show more" only extends the live catalog's own source (Codex P2, PR 413).
  // Before any search, a truncated embedded page offers it, and pressing it runs the first page.

  // Review finding declined (STA-866): a gateway-truncated list gets the OpenRouter search the
  // open-time effect always ran for it, so Show more asks what the page already asked on open.
  const hasMore =
    (Boolean(fetcher) && !searchAsked && catalogSourceActive &&
      Boolean(agent.modelCatalog.truncated || agent.gatewayModels?.truncated)) ||
    (haveLiveResult &&
      liveItemsCurrent &&
      liveItems.length < liveResult!.total &&
      catalogSourceActive);

  return (
    <div className="grid min-w-0 gap-1">
      {hosted ? null : (
      <div
        role="status"
        aria-label={`${label} selection`}
        aria-live="polite"
        aria-atomic="true"
        className={cn(
          "grid min-w-0 gap-1 rounded-sm border p-2 font-mono text-[11px]",
          value ? "border-accent bg-accent-dim" : "border-border text-faint",
        )}
      >
        <span className={cn("font-semibold", notOffered && value ? "text-warn" : "text-accent")}>
          {value ? (notOffered ? "Selected model — not offered" : "✓ Selected model") : "No model selected"}
        </span>
        {value ? (
          <SelectedModelName
            key={JSON.stringify([devUserId, agent.name, value, credentialId])}
            value={value}
            currentName={selectedOption?.displayName !== value ? selectedOption?.displayName : undefined}
          />
        ) : null}
      </div>
      )}
      {hosted ? null : (
      <label htmlFor={id} className="sr-only">
        {label}
      </label>
      )}
      {!hosted || offersFreeOnly ? (
      <div className="flex items-center gap-2">
        {hosted ? null : (
        <input
          ref={inputRef}
          id={id}
          role="combobox"
          aria-label={label}
          aria-expanded="true"
          aria-controls={listboxId}
          aria-activedescendant={
            rows[activeIndex] ? `${id}-option-${activeIndex}` : undefined
          }
          autoComplete="off"
          value={query}
          disabled={disabled}
          placeholder="Search models…"
          className="h-7 min-w-0 flex-1 max-w-[280px] rounded-sm border border-field-border bg-bg px-2 font-mono text-[11px] text-muted disabled:opacity-50"
          onChange={(event) => {
            setQuery(event.target.value);
            setActive(0);
            setSearchAsked(true);
            if (fetcher) setIsSearching(true);
          }}
          onKeyDown={(event) => {
            if (event.key === "ArrowDown") {
              event.preventDefault();
              moveActive(Math.min(activeIndex + 1, rows.length - 1));
            } else if (event.key === "ArrowUp") {
              event.preventDefault();
              moveActive(Math.max(activeIndex - 1, 0));
            } else if (event.key === "Enter") {
              event.preventDefault();
              if (selectableAt(activeIndex)) select(rows[activeIndex]);
            } else if (event.key === "Escape") {
              event.preventDefault();
              setQuery("");
            }
          }}
        />
        )}
        {offersFreeOnly ? (
        <label className="flex items-center gap-1 font-mono text-[10px] text-faint">
          <input
            type="checkbox"
            checked={freeOnly}
            disabled={disabled}
            onChange={(event) => {
              setFreeOnly(event.target.checked);
              setSearchAsked(true);
              if (fetcher) setIsSearching(true);
            }}
          />
          Free only
        </label>
        ) : null}
      </div>
      ) : null}
      <p className="font-mono text-[10px] text-faint">
        {isSearching && catalogSourceActive ? "searching… · " : ""}
        {liveError && catalogSourceActive ? "live search unavailable — showing last known catalog · " : ""}
        {activeGroup
          ? `showing ${rows.filter((option) => !pinnedOnly.has(option)).length} in ${displayLabel(activeGroup)}`
          : `showing ${ranked.length} of ${matchTotal ?? ranked.length}`}
        {effectiveFreshness === "stale" && (catalogSourceActive || Boolean(activeByokRoute))
          ? " · stale catalog"
          : ""}
      </p>
      <div
        // A drop-down has no box pointing at these ids, and each role's list would repeat them.
        id={hosted ? undefined : listboxId}
        role="listbox"
        aria-label={`${label} results`}
        className={cn("grid min-w-0 gap-0.5 overflow-y-auto", hosted ? "max-h-[50vh]" : "max-h-56")}
      >
        {keptPick ? (
          // Free only can hide a pick the list holds, which still has its name.
          <DropdownRow label={selectedOption?.displayName ?? value} detail={notOffered ? "not offered" : undefined} selected disabled />
        ) : null}
        {liveUnavailable ? (
          <p role="status" className="px-1 py-1 font-mono text-[10.5px] text-warn">
            {effectiveReasonLabel ?? "Catalog unavailable."}
          </p>
        ) : null}
        {rows.length === 0 && !liveUnavailable ? (
          <p className="px-1 py-1 font-mono text-[10.5px] text-faint">
            No models match{query ? ` "${query}"` : ""}
            {activeGroup ? ` in ${displayLabel(activeGroup)}` : ""}.
          </p>
        ) : (
          sections.map(({ group, rows: sectionRows }) => (
            <div key={group.key} role="group" aria-label={displayLabel(group)} className="grid min-w-0 gap-0.5">
              <div
                aria-hidden="true"
                className="px-1.5 pt-1.5 pb-0.5 font-mono text-[10px] font-semibold uppercase tracking-wide text-faint"
              >
                {displayLabel(group)} · {groupCount(group, sectionRows)}
              </div>
              {sectionRows.map(({ option, index }) => {
                const isSelfHosted = Boolean(option.selfHosted);
                const enabled = isSelfHosted ? selfHostedFresh && option.available : option.available;
                const reason = enabled
                  ? undefined
                  : isSelfHosted
                    ? (selfHostedReason ?? option.availabilityReason)
                    : option.availabilityReason;
                const reasonLabel = isSelfHosted && reason
                  ? probeReasonLabel(reason)
                  : (catalogUnavailableReasonLabel(
                      reason,
                      option.availabilityReasonFromLive
                        ? "openrouter"
                        : agent.credentialProvider,
                    ) ?? reason);
                const isCurrent = holdsPick(option);
                return (
                  <button
                    key={`${isSelfHosted ? "self-hosted" : "model"}-${modelOptionKey(option)}`}
                    type="button"
                    id={hosted ? undefined : `${id}-option-${index}`}
                    role="option"
                    // The search box is the one tab stop and moves through the rows with the arrows. Where
                    // it is disabled the rows stay tab stops, or no key could reach them.
                    tabIndex={hosted || !disabled ? -1 : undefined}
                    aria-label={optionAccessibleName({ ...option, available: enabled, availabilityReason: reasonLabel }, agent, endpoints)}
                    aria-selected={isCurrent}
                    disabled={!enabled}
                    title={reasonLabel}
                    onMouseEnter={() => setActive(index)}
                    onClick={() => {
                      if (enabled) select(option);
                    }}
                    className={cn(
                      "flex min-w-0 items-start gap-2 rounded-sm border px-1.5 py-1 text-left font-mono text-[11px] text-muted disabled:opacity-50",
                      isCurrent ? "border-accent bg-accent-dim text-accent" : "border-transparent",
                      !hosted && index === activeIndex && !isCurrent && "border-border bg-elev",
                    )}
                  >
                    <span className="grid min-w-0 flex-1 gap-0.5">
                      <span className="break-words font-semibold">{option.displayName}</span>
                      <span className="break-all text-[10px] text-faint">{option.providerModelId}</span>
                      <span className="text-[10px] text-faint">
                        {[optionSummary(option, agent), option.routes.map((route) => routeLabel(route, agent, option, endpoints)).join(" + ")].filter(Boolean).join(" · ")}
                      </span>
                      {reasonLabel ? <span className="text-[10px] text-warn">{reasonLabel}</span> : null}
                      {hosted && isCurrent && notOffered ? <span className="text-[10px] text-warn">not offered</span> : null}
                    </span>
                    {isCurrent ? <span aria-hidden="true" className="shrink-0 font-semibold">✓ Selected</span> : null}
                  </button>
                );
              })}
            </div>
          ))
        )}
      </div>
      {hasMore ? (
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={searchAsked ? loadMore : () => { setSearchAsked(true); setIsSearching(true); }}
            disabled={isLoadingMore}
            className="justify-self-start font-mono text-[10px] text-faint hover:text-accent disabled:opacity-50"
          >
            {isLoadingMore ? "loading…" : "Show more"}
          </button>
          {loadMoreError ? (
            <span role="status" className="font-mono text-[10px] text-warn">
              failed to load more — retry
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
