"use client";

import { useEffect, useId, useRef, useState, useSyncExternalStore } from "react";

import { datasetFilterParams, type DatasetFacets, type DatasetFilters } from "@/data/dataset-client";

const FILTER_EVENT = "benchmark-filters-change";
function subscribe(listener: () => void) {
  window.addEventListener("popstate", listener);
  window.addEventListener(FILTER_EVENT, listener);
  return () => {
    window.removeEventListener("popstate", listener);
    window.removeEventListener(FILTER_EVENT, listener);
  };
}

function filtersFromParams(params: URLSearchParams): DatasetFilters {
  return {
    q: params.get("q")?.trim() || "",
    domain: params.get("domain") || "",
    category: params.get("category") || "",
    searchTasks: params.get("search_tasks") === "true",
  };
}

export function useBenchmarkFilters() {
  const search = useSyncExternalStore(subscribe, () => window.location.search, () => "");
  const filters = filtersFromParams(new URLSearchParams(search));
  function update(patch: DatasetFilters, clear = false) {
    const url = new URL(window.location.href);
    const current = filtersFromParams(url.searchParams);
    for (const key of ["q", "domain", "category", "search_tasks"]) url.searchParams.delete(key);
    datasetFilterParams(clear ? {} : { ...current, ...patch }).forEach((value, key) => url.searchParams.set(key, value));
    if (url.href !== window.location.href) {
      window.history.pushState(null, "", url);
      window.dispatchEvent(new Event(FILTER_EVENT));
    }
  }
  return { filters, update };
}

const controlClass = "w-full rounded-md border border-border bg-surface px-3 py-2 text-sm text-text focus:outline-2 focus:outline-accent";

function KeywordSearch({ value, resetKey, onChange }: { value: string; resetKey: string; onChange: (q: string) => void }) {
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
      setDraft(filtersFromParams(new URLSearchParams(window.location.search)).q || "");
    };
    window.addEventListener("popstate", restore);
    return () => window.removeEventListener("popstate", restore);
  }, []);
  return (
    <label className="flex min-w-56 flex-1 flex-col gap-1 text-xs text-muted">
      Search benchmarks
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

function FacetPicker({ label, value, options, onChange, disabled }: {
  label: string; value: string; options: DatasetFacets["domains"];
  onChange: (value: string) => void; disabled: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [active, setActive] = useState(0);
  const choices = [{ value: "", benchmark_count: 0 }, ...options].filter(
    (option) => (option.value || `All ${label === "Category" ? "categories" : "domains"}`).toLowerCase().includes(search.toLowerCase()),
  );
  const selected = choices[Math.min(active, choices.length - 1)];
  useEffect(() => {
    if (open) document.getElementById(`${id}-option-${active}`)?.scrollIntoView?.({ block: "nearest" });
  }, [active, id, open]);
  function choose(next: string) { onChange(next); setOpen(false); setSearch(""); }
  return (
    <div className="relative min-w-44 flex-1" onBlur={(event) => {
      if (!event.currentTarget.contains(event.relatedTarget)) { setOpen(false); setSearch(""); }
    }}>
      <label htmlFor={id} className="mb-1 block text-xs text-muted">{label}</label>
      <input id={id} role="combobox" aria-expanded={open} aria-controls={`${id}-options`}
        aria-autocomplete="list" aria-activedescendant={open && selected ? `${id}-option-${Math.min(active, choices.length - 1)}` : undefined}
        autoComplete="off" disabled={disabled} className={controlClass}
        value={open ? search : value} placeholder={`All ${label === "Category" ? "categories" : "domains"}`}
        onFocus={() => { setOpen(true); setSearch(""); setActive(0); }}
        onClick={() => setOpen(true)}
        onChange={(event) => { setSearch(event.target.value); setActive(0); setOpen(true); }}
        onKeyDown={(event) => {
          if (event.key === "Escape") { setOpen(false); setSearch(""); }
          if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault(); setOpen(true);
            setActive(Math.max(0, Math.min(choices.length - 1, active + (event.key === "ArrowDown" ? 1 : -1))));
          }
          if (event.key === "Enter" && open && selected) { event.preventDefault(); choose(selected.value); }
        }} />
      {open ? (
        <ul id={`${id}-options`} role="listbox" aria-label={label}
          className="absolute z-20 mt-1 max-h-64 w-full overflow-auto rounded-md border border-border bg-surface p-1 shadow-lg">
          {choices.map((option, index) => (
            <li key={option.value} id={`${id}-option-${index}`} role="option" aria-selected={value === option.value}
              className={`cursor-pointer rounded px-2 py-2 text-sm ${index === active ? "bg-elev text-accent" : "text-muted"}`}
              onMouseDown={(event) => event.preventDefault()} onMouseEnter={() => setActive(index)} onClick={() => choose(option.value)}>
              {option.value || `All ${label === "Category" ? "categories" : "domains"}`}
              {option.value ? <span className="ml-2 text-xs text-faint">{option.benchmark_count} benchmarks</span> : null}
            </li>
          ))}
          {!choices.length ? <li className="p-2 text-xs text-muted">No matching labels</li> : null}
        </ul>
      ) : null}
    </div>
  );
}

export function BenchmarkFilters({ filters, update, facets, facetsLoading }: {
  filters: DatasetFilters; update: (patch: DatasetFilters, clear?: boolean) => void;
  facets?: DatasetFacets; facetsLoading: boolean;
}) {
  const [keywordReset, setKeywordReset] = useState(0);
  const active = Boolean(filters.q || filters.domain || filters.category || filters.searchTasks);
  return (
    <section aria-label="Filter benchmarks" className="mt-5 space-y-3">
      <div className="flex flex-wrap items-end gap-3">
        <KeywordSearch resetKey={JSON.stringify([filters.q, keywordReset])} value={filters.q || ""} onChange={(q) => update({ q })} />
        <FacetPicker label="Domain" value={filters.domain || ""} options={facets?.domains ?? []}
          disabled={facetsLoading} onChange={(domain) => update({ domain })} />
        <FacetPicker label="Category" value={filters.category || ""} options={facets?.categories ?? []}
          disabled={facetsLoading} onChange={(category) => update({ category })} />
      </div>
      <label className="flex items-center gap-2 text-xs text-muted">
        <input type="checkbox" checked={filters.searchTasks ?? false} onChange={(event) => update({ searchTasks: event.target.checked })} />
        Search within tasks
        <span className="text-faint">Include task titles, summaries, and tags</span>
      </label>
      {active ? <div className="flex flex-wrap items-center gap-2 text-xs">
        {(["q", "domain", "category"] as const).map((field) => filters[field] ? (
          <button key={field} type="button" className="rounded-full border border-border px-3 py-1 text-muted"
            aria-label={`Remove ${field === "q" ? "keyword" : field} filter`} onClick={() => update({ [field]: "" })}>
            {field === "q" ? "Keyword" : field === "domain" ? "Domain" : "Category"}: {filters[field]} ×
          </button>
        ) : null)}
        <button type="button" className="text-accent" onClick={() => { setKeywordReset((count) => count + 1); update({}, true); }}>Clear filters</button>
      </div> : null}
    </section>
  );
}
