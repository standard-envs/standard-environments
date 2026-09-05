"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type { AgentRosterEntry } from "@/contracts";
import {
  fetchOpenRouterModelSearch,
  type OpenRouterModelSearchResult,
} from "@/data/client";
import {
  directModelOptions,
  mergeModelOptions,
  platformModelOptions,
  rankAndFilterModelOptions,
  type ModelRoute,
  type OpenRouterModelOption,
} from "@/lib/model-search";
import { cn } from "@/lib/utils";

export type SearchOpenRouterModels = (
  params: {
    q?: string;
    freeOnly?: boolean;
    limit?: number;
    offset?: number;
  },
  signal?: AbortSignal,
) => Promise<OpenRouterModelSearchResult>;

function routeLabel(route: ModelRoute): string {
  return route === "direct" ? "Direct OpenRouter" : "Platform LiteLLM";
}

function optionSummary(option: OpenRouterModelOption): string {
  const tier = option.isFree === undefined ? "" : option.isFree ? "Free" : "Paid";
  const price = option.price
    ? `$${option.price.inputUsdPerToken} input · $${option.price.outputUsdPerToken} output / ${option.price.tokenUnit}`
    : tier
      ? "subscription"
      : "";
  const context = option.contextLength
    ? `${option.contextLength.toLocaleString()} context`
    : "";
  return [tier, price, context].filter(Boolean).join(" · ");
}

function optionAccessibleName(option: OpenRouterModelOption): string {
  const summary = optionSummary(option);
  const routes = option.routes.map(routeLabel).join(" + ");
  const reason = !option.available ? ` — ${option.availabilityReason ?? "unavailable"}` : "";
  return `${option.displayName} (${option.providerModelId})${summary ? ` — ${summary}` : ""} — ${routes}${reason}`;
}

export interface OpenRouterModelComboboxProps {
  readonly id: string;
  readonly label: string;
  readonly agent: AgentRosterEntry;
  readonly value: string;
  readonly disabled?: boolean;
  readonly onSelect: (providerModelId: string) => void;
  /** Enables the live search endpoint (ticket 169) once a caller identity is
   *  known; omitted, the picker searches only the already-fetched catalog. */
  readonly devUserId?: string;
  /** Overrides the search transport -- tests inject a controlled fake here. */
  readonly searchModels?: SearchOpenRouterModels;
  readonly debounceMs?: number;
}

export function OpenRouterModelCombobox({
  id,
  label,
  agent,
  value,
  disabled = false,
  onSelect,
  devUserId,
  searchModels,
  debounceMs = 250,
}: OpenRouterModelComboboxProps) {
  const listboxId = `${id}-listbox`;
  const fetcher = useMemo<SearchOpenRouterModels | undefined>(
    () =>
      searchModels ??
      (devUserId
        ? (params, signal) => fetchOpenRouterModelSearch(devUserId, params, signal)
        : undefined),
    [searchModels, devUserId],
  );

  // A fully local, always-browsable filter: never mirrors `value`, so a
  // harness swap or an externally derived selection can never clobber a
  // query the user is mid-typing (ticket 169 §5), and the box never starts
  // pre-filtered down to just the one already-selected row.
  const [query, setQuery] = useState("");
  const [freeOnly, setFreeOnly] = useState(false);
  const [active, setActive] = useState(0);
  const [liveResult, setLiveResult] =
    useState<OpenRouterModelSearchResult | null>(null);
  const [liveError, setLiveError] = useState(false);
  // Searching starts true whenever a live transport exists: the first
  // effect run always fires a request, so render-time state -- not a
  // setState call inside the effect -- is what should say so from the start.
  const [isSearching, setIsSearching] = useState(() => Boolean(fetcher));
  const [focusNonce, setFocusNonce] = useState(0);
  const inputRef = useRef<HTMLInputElement>(null);
  const requestId = useRef(0);

  useEffect(() => {
    if (!fetcher) return undefined;
    const requestGeneration = ++requestId.current;
    const controller = new AbortController();
    const timer = setTimeout(() => {
      fetcher({ q: query || undefined, freeOnly, limit: 20 }, controller.signal)
        .then((result) => {
          if (requestGeneration !== requestId.current) return;
          setLiveResult(result);
          setLiveError(false);
        })
        .catch(() => {
          if (requestGeneration !== requestId.current) return;
          setLiveError(true);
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
  }, [fetcher, query, freeOnly, debounceMs]);

  const directOptions = useMemo(() => {
    if (fetcher && liveResult && !liveError) {
      return liveResult.items.map((model) => ({
        providerModelId: model.providerModelId,
        displayName: model.displayName,
        isFree: model.isFree,
        price: model.price,
        contextLength: model.contextLength,
        inputModalities: model.inputModalities,
        outputModalities: model.outputModalities,
        supportedParameters: model.supportedParameters,
        available: model.available,
        ...(model.availabilityReason
          ? { availabilityReason: model.availabilityReason }
          : {}),
        routes: ["direct" as const],
      }));
    }
    return directModelOptions(agent);
  }, [fetcher, liveResult, liveError, agent]);

  const merged = useMemo(
    () => mergeModelOptions(directOptions, platformModelOptions(agent)),
    [directOptions, agent],
  );
  const ranked = useMemo(
    () => rankAndFilterModelOptions(merged, { query, freeOnly }),
    [merged, query, freeOnly],
  );

  const selfHostedOptions = useMemo(() => {
    const models = agent.selfHostedModels?.models ?? [];
    return rankAndFilterModelOptions(
      models.map((model) => ({
        providerModelId: model.providerModelId,
        displayName: model.displayName,
        isFree: model.isFree,
        price: model.price,
        contextLength: model.contextLength,
        available: model.available,
        ...(model.availabilityReason
          ? { availabilityReason: model.availabilityReason }
          : {}),
        routes: [] as ModelRoute[],
      })),
      { query },
    );
  }, [agent.selfHostedModels, query]);
  const selfHostedFresh = Boolean(
    agent.selfHostedModels && agent.selfHostedModels.freshness !== "unavailable",
  );
  const selfHostedReason = agent.selfHostedModels?.reason;

  const rows = [...ranked, ...selfHostedOptions];
  // Derived, not stored: a shrinking result set must not leave `active`
  // pointing past the end without a render-time effect writing state back.
  const activeIndex = Math.min(active, Math.max(rows.length - 1, 0));

  // The focus restore reads `inputRef` only inside this effect -- never in a
  // click handler closure -- so a row click stays a plain state update.
  useEffect(() => {
    if (focusNonce > 0) inputRef.current?.focus();
  }, [focusNonce]);

  const select = useCallback(
    (providerModelId: string) => {
      onSelect(providerModelId);
      setQuery("");
      setFocusNonce((nonce) => nonce + 1);
    },
    [onSelect],
  );

  function selectableAt(index: number): boolean {
    if (index < ranked.length) return ranked[index]?.available ?? false;
    return selfHostedFresh && (selfHostedOptions[index - ranked.length]?.available ?? false);
  }

  const providerTotal = fetcher
    ? (liveResult?.providerTotal ?? agent.modelCatalog.providerTotal)
    : agent.modelCatalog.providerTotal;
  const showingCount = ranked.length;

  return (
    <div className="grid min-w-0 gap-1">
      <label htmlFor={id} className="sr-only">
        {label}
      </label>
      <div className="flex items-center gap-2">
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
          className="h-7 min-w-0 flex-1 max-w-[280px] rounded-sm border border-border bg-bg px-2 font-mono text-[11px] text-muted disabled:opacity-50"
          onChange={(event) => {
            setQuery(event.target.value);
            setActive(0);
            if (fetcher) setIsSearching(true);
          }}
          onKeyDown={(event) => {
            if (event.key === "ArrowDown") {
              event.preventDefault();
              setActive(Math.min(activeIndex + 1, rows.length - 1));
            } else if (event.key === "ArrowUp") {
              event.preventDefault();
              setActive(Math.max(activeIndex - 1, 0));
            } else if (event.key === "Enter") {
              event.preventDefault();
              if (selectableAt(activeIndex)) select(rows[activeIndex].providerModelId);
            } else if (event.key === "Escape") {
              event.preventDefault();
              setQuery("");
            }
          }}
        />
        <label className="flex items-center gap-1 font-mono text-[10px] text-faint">
          <input
            type="checkbox"
            checked={freeOnly}
            disabled={disabled}
            onChange={(event) => {
              setFreeOnly(event.target.checked);
              if (fetcher) setIsSearching(true);
            }}
          />
          Free only
        </label>
      </div>
      <p className="font-mono text-[10px] text-faint">
        {isSearching ? "searching… · " : ""}
        {liveError ? "live search unavailable — showing last known catalog · " : ""}
        showing {showingCount} of {providerTotal ?? showingCount}
        {agent.modelCatalog.freshness === "stale" ? " · stale catalog" : ""}
      </p>
      <div
        id={listboxId}
        role="listbox"
        aria-label={`${label} results`}
        className="grid max-h-56 min-w-0 gap-0.5 overflow-y-auto"
      >
        {rows.length === 0 ? (
          <p className="px-1 py-1 font-mono text-[10.5px] text-faint">
            No models match{query ? ` "${query}"` : ""}.
          </p>
        ) : (
          rows.map((option, index) => {
            const isSelfHosted = index >= ranked.length;
            const enabled = isSelfHosted ? selfHostedFresh && option.available : option.available;
            const reason = isSelfHosted
              ? enabled
                ? undefined
                : (selfHostedReason ?? option.availabilityReason)
              : option.availabilityReason;
            const isCurrent = option.providerModelId === value;
            return (
              <button
                key={`${isSelfHosted ? "self-hosted" : "openrouter"}-${option.providerModelId}`}
                type="button"
                id={`${id}-option-${index}`}
                role="option"
                aria-selected={index === activeIndex}
                disabled={!enabled}
                title={reason}
                onMouseEnter={() => setActive(index)}
                onClick={() => {
                  if (enabled) select(option.providerModelId);
                }}
                className={cn(
                  "flex min-w-0 items-center gap-2 px-1.5 py-1 text-left font-mono text-[11px] text-muted disabled:opacity-50",
                  isCurrent && "font-semibold",
                  index === activeIndex && "bg-accent-dim text-accent",
                )}
              >
                <span className="min-w-0 flex-1 truncate">
                  {optionAccessibleName(option)}
                </span>
              </button>
            );
          })
        )}
      </div>
    </div>
  );
}
