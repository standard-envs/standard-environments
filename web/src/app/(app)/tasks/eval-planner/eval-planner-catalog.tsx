"use client";

import { type UseInfiniteQueryResult, type UseQueryResult, queryOptions, useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { z } from "zod";

import { RefinementAvailability } from "@/components/refinement-availability";
import { Chip, type ChipProps } from "@/components/ui/chip";
import { Tile, TileGrid } from "@/components/ui/tile-grid";
import { Failure, UNAVAILABLE } from "@/components/workflow-refinement";
import { DatasetRequestError } from "@/data/dataset-client";
import {
  fetchEvalPlannerCatalog,
  searchEvalPlannerCatalog,
} from "@/data/eval-planner-client";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { cn } from "@/lib/utils";

const PAGE_LIMIT = 60;

const catalogCountsSchema = z
  .object({
    total_indexed: z.number().int().nonnegative().optional(),
    emulators: z.number().int().nonnegative().optional(),
    fake_apps: z.number().int().nonnegative().optional(),
    app_libraries: z.number().int().nonnegative().optional(),
    sim_tools: z.number().int().nonnegative().optional(),
    local_utilities: z.number().int().nonnegative().optional(),
    local_connectors: z.number().int().nonnegative().optional(),
    collections: z.number().int().nonnegative().optional(),
    external_connectors: z.number().int().nonnegative().optional(),
    provenance_only: z.number().int().nonnegative().optional(),
    gyms: z.number().int().nonnegative().optional(),
  })
  .passthrough();

type CatalogCounts = z.infer<typeof catalogCountsSchema>;

const catalogSummarySchema = z
  .object({ counts: catalogCountsSchema.nullish().transform((value) => value ?? undefined) })
  .passthrough();

export interface CatalogItem {
  readonly id: string;
  /** The ID exactly as the service sent it, or empty. */
  readonly catalogId: string;
  readonly name: string;
  readonly source: string;
  readonly tier: string;
  readonly suite: string;
  readonly description: string;
  readonly interfaces: readonly string[];
  readonly storage: string;
  readonly requires: string | null;
  readonly action_count: number | null;
  readonly tool_count: number | null;
  readonly path: string;
}

/** Normalize an object catalog row into displayable fields, or return null for non-objects. */
function parseCatalogItem(row: unknown): CatalogItem | null {
  if (!row || typeof row !== "object" || Array.isArray(row)) return null;
  const raw = row as Record<string, unknown>;
  const name = typeof raw.name === "string" ? raw.name : "";
  const catalogId = typeof raw.id === "string" ? raw.id : "";
  let id = catalogId;
  if (!id.trim()) id = name.trim() ? name : "Unknown entry";
  /** Keep nonnegative integer counts. */
  const count = (value: unknown): number | null =>
    typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;
  return {
    id,
    catalogId,
    name,
    source: typeof raw.source === "string" ? raw.source : "",
    tier: typeof raw.tier === "string" ? raw.tier : "",
    suite: typeof raw.suite === "string" ? raw.suite : "",
    description: typeof raw.description === "string" ? raw.description : "",
    interfaces: Array.isArray(raw.interfaces)
      ? raw.interfaces.filter((value): value is string => typeof value === "string")
      : [],
    storage: typeof raw.storage === "string" ? raw.storage : "",
    requires: typeof raw.requires === "string" ? raw.requires : null,
    action_count: count(raw.action_count),
    tool_count: count(raw.tool_count),
    path: typeof raw.path === "string" ? raw.path : "",
  };
}

const catalogSearchSchema = z
  .object({
    offset: z.number().int().nonnegative(),
    limit: z.number().int().positive(),
    has_more: z.boolean(),
    total_matches: z.number().int().nonnegative(),
    returned: z.number().int().nonnegative().nullish().transform((value) => value ?? undefined),
    counts: catalogCountsSchema.nullish().transform((value) => value ?? undefined),
    items: z.array(z.unknown()),
  })
  .passthrough()
  .transform((page) => {
    const items = page.items.flatMap((row) => {
      const parsed = parseCatalogItem(row);
      return parsed ? [parsed] : [];
    });
    return {
      ...page,
      items,
      rawCount: page.items.length,
      droppedCount: page.items.length - items.length,
    };
  });

type CountKey =
  | "total_indexed"
  | "emulators"
  | "fake_apps"
  | "app_libraries"
  | "sim_tools"
  | "local_utilities"
  | "local_connectors"
  | "collections"
  | "external_connectors"
  | "provenance_only"
  | "gyms";

interface TierOption {
  readonly id: string;
  readonly label: string;
  readonly countKey?: CountKey;
}

const TIER_OPTIONS: readonly TierOption[] = [
  { id: "all", label: "All", countKey: "total_indexed" },
  { id: "emulator", label: "Full Emulators", countKey: "emulators" },
  { id: "fake_app", label: "Offline Fake Apps", countKey: "fake_apps" },
  { id: "app_library", label: "Action Libraries", countKey: "app_libraries" },
  { id: "sim_tool", label: "MiMo SQLite Tools", countKey: "sim_tools" },
  { id: "gym_template", label: "Gym Templates", countKey: "gyms" },
  { id: "local_connector", label: "Local Connectors", countKey: "local_connectors" },
  { id: "local_utility", label: "Local Utilities", countKey: "local_utilities" },
  { id: "collection", label: "Collections", countKey: "collections" },
  { id: "external_connector", label: "External (Schema Only)", countKey: "external_connectors" },
  { id: "provenance_only", label: "Provenance Stubs", countKey: "provenance_only" },
];

const BACKEND_OPTIONS: readonly (readonly [string, string])[] = [
  ["all", "All"],
  ["simulation", "Simulation"],
  ["local_utility", "Local utility"],
  ["local_connector", "Local connector"],
  ["external", "External"],
  ["provenance_only", "Provenance only"],
];

const TIER_META: Readonly<Record<string, readonly [string, ChipProps["tone"]]>> = {
  emulator: ["emulator", "ok"],
  gym_template: ["gym template", "ok"],
  fake_app: ["offline fake", "ok"],
  app_library: ["action library", "accent"],
  sim_tool: ["MiMo SQLite", "accent"],
  local_connector: ["local connector", "accent"],
  local_utility: ["local utility", "accent"],
  collection: ["collection", "neutral"],
  external_connector: ["external (schema only)", "warn"],
  provenance_only: ["provenance stub", "err"],
};

interface FilterState {
  readonly q: string;
  readonly tier: string;
  readonly backend: string;
}

const DEFAULT_FILTERS: FilterState = { q: "", tier: "all", backend: "all" };

/** Return the unavailable copy for 503 responses, otherwise the fallback text. */
function errorText(error: unknown, fallback: string): string {
  return error instanceof DatasetRequestError && error.status === 503 ? UNAVAILABLE : fallback;
}

/** Continue from the last loaded page without cancelling a pending request. */
function loadMore(results: UseInfiniteQueryResult) {
  void results.fetchNextPage({ cancelRefetch: false });
}

/** Share one Retry for simultaneous 503s and keep distinct failures independently retryable. */
function catalogAlerts(catalog: UseQueryResult, results: UseInfiniteQueryResult) {
  const countsError = catalog.isError && errorText(catalog.error, "Could not load catalog counts.");
  let fallback = results.data ? "Could not refresh catalog entries." : "Could not load catalog entries.";
  if (results.isFetchNextPageError) fallback = "Could not load more catalog entries.";
  const searchError = results.isError && errorText(results.error, fallback);

  /** Replay the failed search operation at its original offset. */
  const retrySearch = () => {
    if (results.isFetchNextPageError) loadMore(results);
    else void results.refetch();
  };
  if (countsError === UNAVAILABLE && searchError === UNAVAILABLE) {
    /** Retry both unavailable reads. */
    const retryBoth = () => {
      void catalog.refetch();
      retrySearch();
    };
    return { topAlert: <Failure text={UNAVAILABLE} onRetry={retryBoth} />, nextPageAlert: null };
  }

  const searchAlert = searchError && <Failure text={searchError} onRetry={retrySearch} />;
  return {
    topAlert: (
      <>
        {countsError && <Failure text={countsError} onRetry={() => void catalog.refetch()} />}
        {!results.isFetchNextPageError && searchAlert}
      </>
    ),
    nextPageAlert: results.isFetchNextPageError && searchAlert,
  };
}

/** Standalone read-only Eval Planner Catalog Browser gated on refinement availability. */
export function EvalPlannerCatalog({ userId }: { userId: string }) {
  return (
    <RefinementAvailability userId={userId}>
      <ConfiguredCatalogBrowser userId={userId} listReady={false} />
    </RefinementAvailability>
  );
}

/** Share the catalog's counts and scope options between the App Library and the scope editor. */
export function catalogQuery(userId: string) {
  return queryOptions({
    queryKey: ["eval-planner-catalog", userId],
    retry: false,
    queryFn: async ({ signal }) => {
      const response = await fetchEvalPlannerCatalog({ signal });
      return catalogSummarySchema.parse(response.catalog);
    },
  });
}

/** Render catalog counts and search results inside the caller's refinement availability check. */
export function ConfiguredCatalogBrowser({ userId, listReady, entryAction }: {
  userId: string;
  listReady: boolean;
  /** Controls for one entry, drawn only while the results on screen answer the current search. */
  entryAction?: (item: CatalogItem) => ReactNode;
}) {
  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTERS);
  const catalog = useQuery(catalogQuery(userId));
  const results = useInfiniteQuery({
    queryKey: ["eval-planner-catalog-search", userId, filters],
    initialPageParam: 0,
    retry: false,
    queryFn: async ({ pageParam, signal }) => {
      const response = await searchEvalPlannerCatalog(
        {
          ...(filters.q ? { q: filters.q } : {}),
          tier: filters.tier,
          backend: filters.backend,
          limit: PAGE_LIMIT,
          offset: pageParam,
        },
        { signal },
      );
      return catalogSearchSchema.parse(response.search);
    },
    getNextPageParam: (page) => {
      const advance = page.returned ?? page.rawCount;
      return page.has_more && advance > 0 ? page.offset + advance : undefined;
    },
    placeholderData: (previous) => previous,
  });

  useMarkContent(
    listReady && !results.isPlaceholderData &&
    queryView(catalog, { keepsData: true }) === "content" &&
    queryView(results, { keepsData: true }) === "content",
  );

  const { topAlert, nextPageAlert } = catalogAlerts(catalog, results);
  const pages = results.data?.pages ?? [];
  const items = pages.flatMap((page) => page.items);
  const current = !results.isPlaceholderData && (!results.isError || results.isFetchNextPageError);
  const droppedCount = pages.reduce((sum, page) => sum + page.droppedCount, 0);
  const counts = catalog.data?.counts ?? pages[0]?.counts;
  const totalMatches = pages[pages.length - 1]?.total_matches;

  let body: ReactNode = null;
  if (!results.data && !results.isError) {
    body = <p role="status" className="font-mono text-[11px] text-faint">Loading catalog…</p>;
  } else if (results.data) {
    body = (
      <div className="grid min-w-0 gap-3" aria-busy={results.isPlaceholderData}>
        {results.isPlaceholderData ? (
          <p role="status" className="font-mono text-[11px] text-faint">Updating catalog…</p>
        ) : null}
        {droppedCount > 0 ? (
          <Failure
            text={`${droppedCount} catalog ${droppedCount === 1 ? "entry" : "entries"} could not be displayed.`}
          />
        ) : null}
        {items.length > 0 ? (
          <TileGrid as="ul" aria-label="Catalog entries">
            {items.map((item, index) => (
              <CatalogTile
                key={`${item.source || item.tier}:${item.tier}:${item.id}:${item.path}:${index}`}
                item={item}
                action={current ? entryAction?.(item) : undefined}
              />
            ))}
          </TileGrid>
        ) : (
          <p className="font-mono text-[11px] text-faint">No catalog entries match.</p>
        )}
        {nextPageAlert}
        {results.hasNextPage && !results.isFetchNextPageError ? (
          <button
            type="button"
            className="button-secondary justify-self-start"
            disabled={results.isFetching}
            onClick={() => loadMore(results)}
          >
            Show more
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <section aria-label="Eval Planner catalog" className="grid min-h-0 min-w-0 content-start gap-3">
      {topAlert}
      <CatalogFilters
        value={filters}
        counts={counts}
        totalMatches={totalMatches}
        onChange={setFilters}
      />
      {body}
    </section>
  );
}

/** Return the shared button classes for a tier or backend filter pill. */
function pillClass(active: boolean): string {
  return cn(
    "inline-flex min-w-0 items-baseline gap-1.5 rounded-lg border px-2.5 py-1.5 text-left text-[11.5px]",
    active
      ? "border-accent bg-accent-dim text-accent"
      : "border-border bg-panel text-muted hover:border-accent/50 hover:text-text",
  );
}

/** Search input and native `aria-pressed` tier and backend filter groups. */
function CatalogFilters({
  value,
  counts,
  totalMatches,
  onChange,
}: {
  value: FilterState;
  counts?: CatalogCounts;
  totalMatches?: number;
  onChange: (next: FilterState) => void;
}) {
  const [draftQ, setDraftQ] = useState(value.q);

  /** Commit the trimmed query string when it differs from the active filter. */
  const commitQ = () => {
    const next = draftQ.trim();
    setDraftQ(next);
    if (next !== value.q) onChange({ ...value, q: next });
  };

  return (
    <div className="grid min-w-0 gap-2.5">
      <div
        role="search"
        aria-label="Catalog filters"
        className="flex min-w-0 flex-wrap items-end gap-2"
      >
        <label className="grid min-w-0 flex-1 basis-56 gap-1">
          <span className="font-mono text-[10.5px] text-faint">Search catalog</span>
          <input
            type="search"
            className="input w-full min-w-0 text-[12px]"
            placeholder="App, emulator, tool or provider"
            value={draftQ}
            onChange={(event) => {
              const next = event.target.value;
              setDraftQ(next);
              if (next === "" && value.q !== "") onChange({ ...value, q: "" });
            }}
            onBlur={commitQ}
            onKeyDown={(event) => {
              if (event.key === "Enter") commitQ();
            }}
          />
        </label>
        {totalMatches !== undefined ? (
          <span className="pb-2 font-mono text-[11px] tabular-nums text-faint">
            {totalMatches.toLocaleString()} {totalMatches === 1 ? "match" : "matches"}
          </span>
        ) : null}
      </div>

      <div role="group" aria-label="Tier" className="flex min-w-0 flex-wrap gap-1.5">
        {TIER_OPTIONS.map((option) => {
          const active = value.tier === option.id;
          const count = option.countKey ? counts?.[option.countKey] : undefined;
          return (
            <button
              key={option.id}
              type="button"
              aria-pressed={active}
              className={pillClass(active)}
              onClick={() => onChange({ ...value, tier: option.id })}
            >
              <span className="min-w-0 break-words font-medium">{option.label}</span>
              {count !== undefined ? (
                <span className="font-mono text-[10.5px] tabular-nums text-faint">
                  {count.toLocaleString()}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>

      <div role="group" aria-label="Backend" className="flex min-w-0 flex-wrap gap-1.5">
        {BACKEND_OPTIONS.map(([id, label]) => {
          const active = value.backend === id;
          return (
            <button
              key={id}
              type="button"
              aria-pressed={active}
              className={pillClass(active)}
              onClick={() => onChange({ ...value, backend: id })}
            >
              {label}
            </button>
          );
        })}
      </div>
    </div>
  );
}

/** One catalog entry rendered inside a shared `Tile`, with the caller's controls when given. */
function CatalogTile({ item, action }: { item: CatalogItem; action?: ReactNode }) {
  const [tierLabel, tierTone] = Object.hasOwn(TIER_META, item.tier)
    ? TIER_META[item.tier]
    : [item.tier || "entry", "neutral"] as const;
  const showName = Boolean(item.name && item.name !== item.id);
  return (
    <Tile as="li" className="gap-2 p-4">
      <div className="grid min-w-0 gap-0.5">
        <div className="flex min-w-0 flex-wrap items-center gap-1.5">
          <span className="min-w-0 break-all font-mono text-[12.5px] font-semibold text-text">
            {item.id}
          </span>
          <Chip tone={tierTone}>{tierLabel}</Chip>
        </div>
        {showName ? (
          <span className="min-w-0 break-words text-[12px] text-muted">{item.name}</span>
        ) : null}
        {item.path ? (
          <span className="min-w-0 break-all font-mono text-[10.5px] text-faint">{item.path}</span>
        ) : null}
      </div>

      {item.description ? (
        <p className="min-w-0 break-words text-[12px] leading-relaxed text-muted">
          {item.description}
        </p>
      ) : null}

      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
        {item.suite && item.suite !== item.id ? <Chip tone="neutral">{item.suite}</Chip> : null}
        {item.requires ? <Chip tone="warn">{`needs ${item.requires}`}</Chip> : null}
        {item.interfaces.map((iface, index) => (
          <Chip key={`${iface}:${index}`} tone="neutral" className="font-mono">
            {iface}
          </Chip>
        ))}
        {item.action_count ? (
          <Chip tone="ok" className="font-mono tabular-nums">
            {`${item.action_count} actions`}
          </Chip>
        ) : null}
        {item.tool_count ? (
          <Chip tone="accent" className="font-mono tabular-nums">
            {`${item.tool_count} tools`}
          </Chip>
        ) : null}
      </div>

      {item.storage ? (
        <span className="font-mono text-[10.5px] text-faint">{item.storage}</span>
      ) : null}
      {action}
    </Tile>
  );
}
