"use client";

import { useEffect, useId, useMemo, useRef, useState, useSyncExternalStore } from "react";

import type { SearchFacetCounts, SearchFilterState } from "@/components/search/types";
import { SearchFacetFilterBar } from "@/components/search";
import { Button } from "@/components/ui/button";
import { type DatasetFilters } from "@/data/dataset-client";
import {
  hasAdvancedSearchV2Filters,
  parseSearchV2Url,
  SEARCH_FACET_SEEDS,
  taxonomyFacetLabels,
  writeSearchV2Url,
  type RankedUrlPatch,
} from "@/data/search-v2-url";

/** One selectable Library facet option with an optional benchmark count. */
export interface BenchmarkFacetOption {
  readonly key: string;
  readonly label: string;
  readonly value: string;
  readonly benchmark_count?: number;
}

/** Domain and capability options rendered by `BenchmarkFilters`. */
export interface BenchmarkFacetOptions {
  readonly domains: readonly BenchmarkFacetOption[];
  readonly capabilities?: readonly BenchmarkFacetOption[];
  readonly categories?: readonly BenchmarkFacetOption[];
}

const FILTER_EVENT = "benchmark-filters-change";

/** Subscribe to browser history navigation and local benchmark filter updates. */
function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener);
  window.addEventListener(FILTER_EVENT, listener);
  return () => {
    window.removeEventListener("popstate", listener);
    window.removeEventListener(FILTER_EVENT, listener);
  };
}

/** Normalize a scalar or array legacy filter input into a string array. */
function toValueList(value: string | readonly string[] | undefined): string[] {
  if (value === undefined) return [];
  return typeof value === "string" ? [value] : [...value];
}

/** Map one Search v2 facet bucket record into sorted Library combobox options, keeping same-axis choices selectable. */
function rankedAxisOptions(
  counts: Readonly<Record<string, number>> | undefined,
  labels: Readonly<Record<string, string>> | undefined,
  selected: readonly string[],
): BenchmarkFacetOption[] {
  const keys = new Set<string>([
    ...Object.keys(counts ?? {}),
    ...selected,
    ...(selected.length > 0 ? Object.keys(labels ?? {}) : []),
  ]);
  return [...keys]
    .map(/** Build one Library facet option, omitting narrowed-out counts instead of fabricating zero. */ (key) => {
      const label = labels?.[key] ?? key;
      let benchmarkCount = counts?.[key];
      if (benchmarkCount === undefined && selected.length === 0) benchmarkCount = 0;
      return { key, label, value: label, benchmark_count: benchmarkCount };
    })
    .sort(/** Sort counted options descending ahead of uncounted options, then by label and key. */ (left, right) => {
      const leftRank = left.benchmark_count ?? -1;
      const rightRank = right.benchmark_count ?? -1;
      if (rightRank !== leftRank) return rightRank - leftRank;
      if (left.label !== right.label) return left.label < right.label ? -1 : 1;
      return left.key < right.key ? -1 : left.key > right.key ? 1 : 0;
    });
}

/** Convert Search v2 `facets` into the `BenchmarkFacetOptions` shape consumed by `BenchmarkFilters`. */
export function rankedFacetsToDatasetFacets(
  facets: SearchFacetCounts | undefined,
  selectedDomains: readonly string[],
  selectedCapabilities: readonly string[],
): BenchmarkFacetOptions | undefined {
  if (!facets) return undefined;
  const labels = taxonomyFacetLabels();
  const domains = rankedAxisOptions(facets.domains, labels.domains, selectedDomains);
  const capabilities = rankedAxisOptions(facets.capabilities, labels.capabilities, selectedCapabilities);
  return { domains, capabilities, categories: capabilities };
}

/** Read and update `/benchmarks` filter state in the browser URL. */
export function useBenchmarkFilters() {
  const search = useSyncExternalStore(subscribe, () => window.location.search, () => "");
  const urlState = useMemo(
    /** Memoize parsed URL state on the location search string for stable downstream hook deps. */
    () => parseSearchV2Url(new URLSearchParams(search)),
    [search],
  );
  const filters: DatasetFilters = useMemo(
    /** Project legacy `DatasetFilters` from the memoized ranked URL state. */
    () => ({ q: urlState.q, domain: urlState.filters.domain, capability: urlState.filters.capability }),
    [urlState],
  );

  /** Patch any Search v2 URL parameter while keeping unrelated params intact. */
  function updateUrlState(patch: RankedUrlPatch, clear = false) {
    const url = writeSearchV2Url(new URL(window.location.href), patch, clear);
    if (url.href !== window.location.href) {
      window.history.pushState(null, "", url);
      window.dispatchEvent(new Event(FILTER_EVENT));
    }
  }

  /** Update legacy `q`, `domain`, and `capability` filters while delegating to `writeSearchV2Url`. */
  function update(patch: DatasetFilters, clear = false) {
    if (clear) {
      updateUrlState({}, true);
      return;
    }
    const nextFilters: NonNullable<RankedUrlPatch["filters"]> = {
      ...("domain" in patch ? { domain: toValueList(patch.domain) } : {}),
      ...("capability" in patch || "category" in patch
        ? { capability: [...toValueList(patch.capability), ...toValueList(patch.category)] }
        : {}),
    };
    updateUrlState(
      {
        ...("q" in patch ? { q: patch.q ?? "" } : {}),
        ...(Object.keys(nextFilters).length > 0 ? { filters: nextFilters } : {}),
      },
      false,
    );
  }

  return { filters, urlState, update, updateUrlState, search };
}

const controlClass = "w-full rounded-md border border-field-border bg-surface px-3 py-2 text-sm text-text focus:outline-2 focus:outline-accent";

/** Debounce the keyword while preserving filter edits and restoring history on Back. */
export function KeywordSearch({ value, resetKey, onChange, label = "Search benchmarks" }: {
  value: string; resetKey: string; onChange: (q: string) => void; label?: string;
}) {
  const [draft, setDraft] = useState(value);
  const [previousKey, setPreviousKey] = useState(resetKey);
  if (previousKey !== resetKey) {
    setPreviousKey(resetKey);
    setDraft(value);
  }
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => { if (timer.current) clearTimeout(timer.current); }, [resetKey]);
  useEffect(() => {
    const restore = () => {
      if (timer.current) clearTimeout(timer.current);
      setDraft(parseSearchV2Url(new URLSearchParams(window.location.search)).q);
    };
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, []);
  return (
    <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">
      {label}
      <input type="search" className={controlClass} placeholder="Try health or finance…" value={draft}
        onChange={(event) => {
          const next = event.target.value;
          setDraft(next);
          if (timer.current) clearTimeout(timer.current);
          timer.current = setTimeout(() => onChange(next), 300);
        }} />
    </label>
  );
}

function FacetPicker({ label, values, options, onChange, disabled }: {
  label: "Domain" | "Capability"; values: readonly string[]; options: readonly BenchmarkFacetOption[];
  onChange: (values: readonly string[]) => void; disabled: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [active, setActive] = useState(0);
  const plural = label === "Capability" ? "capabilities" : "domains";
  const choices = [null, ...options].filter(
    (option) => (option?.label ?? `All ${plural}`).toLowerCase().includes(search.toLowerCase()),
  );
  const selected = choices[Math.min(active, choices.length - 1)];
  useEffect(() => {
    if (open) document.getElementById(`${id}-option-${active}`)?.scrollIntoView?.({ block: "nearest" });
  }, [active, id, open]);
  function choose(option: BenchmarkFacetOption | null) {
    if (!option) onChange([]);
    else onChange(values.includes(option.key) ? values.filter((value) => value !== option.key) : [...values, option.key]);
    setSearch("");
    setActive(0);
  }
  const displayValue = options.filter((option) => values.includes(option.key)).map((option) => option.label).join(", ");
  return (
    <div className="relative min-w-44 flex-1" onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) { setOpen(false); setSearch(""); }
    }}>
      <label htmlFor={id} className="mb-1 block text-xs text-muted">{label}</label>
      <input id={id} role="combobox" aria-expanded={open} aria-controls={`${id}-options`}
        aria-autocomplete="list" aria-activedescendant={open && selected !== undefined ? `${id}-option-${Math.min(active, choices.length - 1)}` : undefined}
        autoComplete="off" disabled={disabled} className={controlClass}
        value={open ? search : displayValue} placeholder={`All ${plural}`}
        onFocus={() => { setOpen(true); setSearch(""); setActive(0); }}
        onClick={() => setOpen(true)}
        onChange={(event) => { setSearch(event.target.value); setActive(0); setOpen(true); }}
        onKeyDown={(event) => {
          if (event.key === "Escape") { setOpen(false); setSearch(""); }
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault(); setOpen(true);
            setActive(Math.max(0, Math.min(choices.length - 1, active + (event.key === "ArrowDown" ? 1 : -1))));
          }
          if (event.key === "Enter" && open && selected !== undefined) { event.preventDefault(); choose(selected); }
        }} />
      {open ? (
        <ul id={`${id}-options`} role="listbox" aria-label={label}
          className="absolute z-20 mt-1 max-h-64 w-full overflow-auto rounded-md border border-border bg-surface p-1 shadow-lg">
          {choices.map((option, index) => (
            <li key={option?.key ?? "all"} id={`${id}-option-${index}`} role="option"
              aria-selected={option ? values.includes(option.key) : values.length === 0}
              className={`cursor-pointer rounded px-2 py-2 text-sm ${index === active ? "bg-elev text-accent" : "text-muted"}`}
              onMouseDown={(event) => event.preventDefault()} onMouseEnter={() => setActive(index)} onClick={() => choose(option)}>
              {option?.label ?? `All ${plural}`}
              {option && option.benchmark_count !== undefined ? <span className="ml-2 text-xs text-faint">{option.benchmark_count} benchmarks</span> : null}
            </li>
          ))}
          {!choices.length ? <li className="p-2 text-xs text-muted">No matching labels</li> : null}
        </ul>
      ) : null}
    </div>
  );
}

/** Format active runtime bounds for the removable filter chip. */
function formatRuntimeRange(min: number | null, max: number | null): string {
  if (min !== null && max !== null) return `${min}s–${max}s`;
  if (min !== null) return `≥ ${min}s`;
  return `≤ ${max}s`;
}

/** Render Library keyword, taxonomy, and active advanced URL filter controls. */
export function BenchmarkFilters({ filters, update, facets, facetsLoading, advancedFilters, rankedFacets, onUpdateUrlState }: {
  filters: DatasetFilters; update: (patch: DatasetFilters, clear?: boolean) => void;
  facets?: BenchmarkFacetOptions; facetsLoading: boolean;
  rankedFacets?: SearchFacetCounts;
  advancedFilters?: SearchFilterState; onUpdateUrlState?: (patch: RankedUrlPatch, clear?: boolean) => void;
}) {
  const [keywordReset, setKeywordReset] = useState(0);
  const domains = typeof filters.domain === "string" ? [filters.domain].filter(Boolean) : filters.domain ?? [];
  const capabilities = typeof filters.capability === "string"
    ? [filters.capability].filter(Boolean)
    : filters.capability ?? (filters.category ? [filters.category] : []);
  const hasAdvanced = advancedFilters ? hasAdvancedSearchV2Filters(advancedFilters) : false;
  const [expanded, setExpanded] = useState(hasAdvanced);
  const [previousAdvanced, setPreviousAdvanced] = useState(hasAdvanced);
  if (hasAdvanced !== previousAdvanced) {
    setPreviousAdvanced(hasAdvanced);
    if (hasAdvanced) setExpanded(true);
  }
  const active = Boolean(filters.q || domains.length || capabilities.length || hasAdvanced);
  const labels = taxonomyFacetLabels();
  const labelFor = (
    key: string,
    options: readonly BenchmarkFacetOption[],
    fallback?: Readonly<Record<string, string>>,
  ) => options.find((option) => option.key === key)?.label ?? fallback?.[key] ?? key;
  const hasRuntime = advancedFilters !== undefined && (advancedFilters.minRuntimeSec !== null || advancedFilters.maxRuntimeSec !== null);
  return (
    <section aria-label="Filter benchmarks" className="mt-5 space-y-3">
      <div className="flex flex-wrap items-end gap-3">
        <KeywordSearch resetKey={JSON.stringify([filters.q, keywordReset])} value={filters.q || ""} onChange={(q) => update({ q })} />
        <FacetPicker label="Domain" values={domains} options={facets?.domains ?? []}
          disabled={facetsLoading} onChange={(domain) => update({ domain })} />
        <FacetPicker label="Capability" values={capabilities} options={facets?.capabilities ?? facets?.categories ?? []}
          disabled={facetsLoading} onChange={(capability) => update({ capability })} />
        {advancedFilters && onUpdateUrlState ? (
          <Button type="button" aria-expanded={expanded} onClick={/** Toggle advanced pickers. */ () => setExpanded(!expanded)}>
            More filters
          </Button>
        ) : null}
      </div>
      {expanded && advancedFilters && onUpdateUrlState ? (
        <SearchFacetFilterBar axes={["apps", "mcps", "difficulty", "empirical_difficulty"]}
          value={advancedFilters} facets={rankedFacets} labels={labels}
          seedOptions={SEARCH_FACET_SEEDS} allowCustomAxes={["apps", "mcps"]}
          onChange={/** Preserve keyword and unrelated parameters. */ (filters) => onUpdateUrlState({ filters })} />
      ) : null}
      {active ? <div className="flex flex-wrap items-center gap-2 text-xs">
        {filters.q ? <button type="button" className="rounded-full border border-border px-3 py-1 text-muted"
          aria-label="Remove keyword filter" onClick={() => update({ q: "" })}>Keyword: {filters.q} ×</button> : null}
        {domains.map((domain) => <button key={`domain-${domain}`} type="button"
          className="rounded-full border border-border px-3 py-1 text-muted"
          aria-label={`Remove Domain ${labelFor(domain, facets?.domains ?? [], labels.domains)} filter`}
          onClick={() => update({ domain: domains.filter((value) => value !== domain) })}>
          Domain: {labelFor(domain, facets?.domains ?? [], labels.domains)} ×
        </button>)}
        {capabilities.map((capability) => <button key={`capability-${capability}`} type="button"
          className="rounded-full border border-border px-3 py-1 text-muted"
          aria-label={`Remove Capability ${labelFor(capability, facets?.capabilities ?? facets?.categories ?? [], labels.capabilities)} filter`}
          onClick={() => update({ capability: capabilities.filter((value) => value !== capability) })}>
          Capability: {labelFor(capability, facets?.capabilities ?? facets?.categories ?? [], labels.capabilities)} ×
        </button>)}
        {advancedFilters && onUpdateUrlState ? (
          <>
            {advancedFilters.appSlug.map(/** Render a removable chip for one App filter. */ (app) => (
              <button key={`app-${app}`} type="button" className="rounded-full border border-border px-3 py-1 text-muted"
                aria-label={`Remove App ${app} filter`}
                onClick={/** Remove this App value from the URL. */ () => onUpdateUrlState({ filters: { appSlug: advancedFilters.appSlug.filter((v) => v !== app) } })}>
                App: {app} ×
              </button>
            ))}
            {advancedFilters.mcp.map(/** Render a removable chip for one Named MCP filter. */ (mcp) => (
              <button key={`mcp-${mcp}`} type="button" className="rounded-full border border-border px-3 py-1 text-muted"
                aria-label={`Remove Named MCP ${mcp} filter`}
                onClick={/** Remove this Named MCP value from the URL. */ () => onUpdateUrlState({ filters: { mcp: advancedFilters.mcp.filter((v) => v !== mcp) } })}>
                Named MCP: {mcp} ×
              </button>
            ))}
            {advancedFilters.difficulty.map(/** Render a removable chip for one Declared difficulty filter. */ (diff) => {
              const label = labels.difficulty?.[diff] ?? diff;
              return (
                <button key={`difficulty-${diff}`} type="button" className="rounded-full border border-border px-3 py-1 text-muted"
                  aria-label={`Remove Declared difficulty ${label} filter`}
                  onClick={/** Remove this declared difficulty value from the URL. */ () => onUpdateUrlState({ filters: { difficulty: advancedFilters.difficulty.filter((v) => v !== diff) } })}>
                  Declared difficulty: {label} ×
                </button>
              );
            })}
            {advancedFilters.empiricalDifficulty.map(/** Render a removable chip for one Empirical difficulty filter. */ (band) => {
              const label = labels.empirical_difficulty?.[band] ?? band;
              return (
                <button key={`empirical-${band}`} type="button" className="rounded-full border border-border px-3 py-1 text-muted"
                  aria-label={`Remove Empirical difficulty ${label} filter`}
                  onClick={/** Remove this empirical difficulty value from the URL. */ () => onUpdateUrlState({ filters: { empiricalDifficulty: advancedFilters.empiricalDifficulty.filter((v) => v !== band) } })}>
                  Empirical difficulty: {label} ×
                </button>
              );
            })}
            {hasRuntime ? (
              <button type="button" className="rounded-full border border-border px-3 py-1 text-muted"
                aria-label="Remove Runtime filter"
                onClick={/** Clear active runtime bounds from the URL. */ () => onUpdateUrlState({ filters: { minRuntimeSec: null, maxRuntimeSec: null } })}>
                Runtime: {formatRuntimeRange(advancedFilters.minRuntimeSec, advancedFilters.maxRuntimeSec)} ×
              </button>
            ) : null}
          </>
        ) : null}
        <button type="button" className="text-accent" onClick={() => { setKeywordReset((count) => count + 1); update({}, true); }}>Clear filters</button>
      </div> : null}
    </section>
  );
}
