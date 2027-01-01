"use client";

import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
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

const catalogItemSchema = z
  .object({
    id: z.string(),
    name: z.string().nullish().transform((value) => value ?? undefined),
    source: z.string().nullish().transform((value) => value ?? ""),
    tier: z.string(),
    suite: z.string().nullish().transform((value) => value ?? ""),
    description: z.string().nullish().transform((value) => value ?? ""),
    interfaces: z.array(z.string()).nullish().transform((value) => value ?? []),
    storage: z.string().nullish().transform((value) => value ?? ""),
    requires: z.string().nullish(),
    action_count: z.number().int().nonnegative().nullish(),
    tool_count: z.number().int().nonnegative().nullish(),
    path: z.string().nullish().transform((value) => value ?? ""),
  })
  .passthrough();

type CatalogItem = z.infer<typeof catalogItemSchema>;

const catalogSearchSchema = z
  .object({
    offset: z.number().int().nonnegative(),
    limit: z.number().int().positive(),
    has_more: z.boolean(),
    total_matches: z.number().int().nonnegative(),
    returned: z.number().int().nonnegative().nullish().transform((value) => value ?? undefined),
    counts: catalogCountsSchema.nullish().transform((value) => value ?? undefined),
    items: z.array(z.unknown()).transform((rows) =>
      rows.flatMap((row) => {
        const parsed = catalogItemSchema.safeParse(row);
        return parsed.success ? [parsed.data] : [];
      }),
    ),
  })
  .passthrough();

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

/** Return the error's HTTP status when it came from `DatasetRequestError`. */
function statusOf(error: unknown): number | undefined {
  return error instanceof DatasetRequestError ? error.status : undefined;
}

/** Return the unavailable copy for 503 responses, otherwise the fallback text. */
function errorText(error: unknown, fallback: string): string {
  return statusOf(error) === 503 ? UNAVAILABLE : fallback;
}

/** Standalone read-only Eval Planner Catalog Browser gated on refinement availability. */
export function EvalPlannerCatalog({ userId }: { userId: string }) {
  return (
    <section
      aria-label="Eval Planner catalog"
      className="grid min-h-0 min-w-0 content-start gap-3"
    >
      <RefinementAvailability userId={userId}>
        <ConfiguredCatalogBrowser userId={userId} />
      </RefinementAvailability>
    </section>
  );
}

/** Load catalog counts and paginated search results without polling or mutating state. */
function ConfiguredCatalogBrowser({ userId }: { userId: string }) {
  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTERS);
  const catalog = useQuery({
    queryKey: ["eval-planner-catalog", userId],
    queryFn: async ({ signal }) => {
      const response = await fetchEvalPlannerCatalog({ signal });
      return catalogSummarySchema.parse(response.catalog);
    },
  });
  const results = useInfiniteQuery({
    queryKey: ["eval-planner-catalog-search", userId, filters],
    initialPageParam: 0,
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
      const advance = page.items.length > 0 ? (page.returned ?? page.items.length) : 0;
      return page.has_more && advance > 0 ? page.offset + advance : undefined;
    },
    placeholderData: (previous) => previous,
  });

  /** Retry the catalog summary counts query. */
  const retryCatalog = () => void catalog.refetch();
  /** Retry the active catalog search query. */
  const retrySearch = () => void results.refetch();
  /** Retry loading the next page of catalog results. */
  const retryNextPage = () => void results.fetchNextPage({ cancelRefetch: false });
  /** Retry both queries when the service returns 503 for both. */
  const retryBoth = () => {
    void catalog.refetch();
    void results.refetch();
  };
  const bothUnavailable =
    catalog.isError &&
    results.isError &&
    !results.isFetchNextPageError &&
    statusOf(catalog.error) === 503 &&
    statusOf(results.error) === 503;
  const pages = results.data?.pages ?? [];
  const items = pages.flatMap((page) => page.items);
  const counts = catalog.data?.counts ?? pages[0]?.counts;
  const totalMatches = pages[pages.length - 1]?.total_matches;

  let body: ReactNode = null;
  if (!results.data && results.isError) {
    body = bothUnavailable ? null : (
      <Failure
        text={errorText(results.error, "Could not load catalog entries.")}
        onRetry={retrySearch}
      />
    );
  } else if (!results.data) {
    body = <p role="status" className="font-mono text-[11px] text-faint">Loading catalog…</p>;
  } else {
    body = (
      <div className="grid min-w-0 gap-3" aria-busy={results.isPlaceholderData}>
        {results.isPlaceholderData ? (
          <p role="status" className="font-mono text-[11px] text-faint">Updating catalog…</p>
        ) : null}
        {results.isError && !results.isFetchNextPageError && !bothUnavailable ? (
          <Failure
            text={errorText(results.error, "Could not refresh catalog entries.")}
            onRetry={retrySearch}
          />
        ) : null}
        {items.length > 0 ? (
          <TileGrid as="ul" aria-label="Catalog entries">
            {items.map((item) => (
              <CatalogTile key={`${item.source || item.tier}:${item.id}`} item={item} />
            ))}
          </TileGrid>
        ) : (
          <p className="font-mono text-[11px] text-faint">No catalog entries match.</p>
        )}
        {results.isFetchNextPageError ? (
          <Failure
            text={errorText(results.error, "Could not load more catalog entries.")}
            onRetry={retryNextPage}
          />
        ) : null}
        {results.hasNextPage && !results.isFetchNextPageError ? (
          <button
            type="button"
            className="button-secondary justify-self-start"
            disabled={results.isFetching}
            onClick={retryNextPage}
          >
            Show more
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <>
      {bothUnavailable ? (
        <Failure text={UNAVAILABLE} onRetry={retryBoth} />
      ) : catalog.isError ? (
        <Failure
          text={errorText(catalog.error, "Could not load catalog counts.")}
          onRetry={retryCatalog}
        />
      ) : null}
      <CatalogFilters
        value={filters}
        counts={counts}
        totalMatches={totalMatches}
        onChange={setFilters}
      />
      {body}
    </>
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
  const pillBase =
    "inline-flex min-w-0 items-baseline gap-1.5 rounded-lg border px-2.5 py-1.5 text-left text-[11.5px]";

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
              className={cn(
                pillBase,
                active
                  ? "border-accent bg-accent-dim text-accent"
                  : "border-border bg-panel text-muted hover:border-accent/50 hover:text-text",
              )}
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
              className={cn(
                pillBase,
                active
                  ? "border-accent bg-accent-dim text-accent"
                  : "border-border bg-panel text-muted hover:border-accent/50 hover:text-text",
              )}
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

/** One read-only catalog entry rendered inside a shared `Tile`. */
function CatalogTile({ item }: { item: CatalogItem }) {
  const [tierLabel, tierTone] = TIER_META[item.tier] ?? [item.tier || "entry", "neutral"];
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
        <span className="min-w-0 break-all font-mono text-[10.5px] text-faint">{item.path}</span>
      </div>

      {item.description ? (
        <p className="min-w-0 break-words text-[12px] leading-relaxed text-muted">
          {item.description}
        </p>
      ) : null}

      <div className="flex min-w-0 flex-wrap items-center gap-1.5">
        {item.suite && item.suite !== item.id ? <Chip tone="neutral">{item.suite}</Chip> : null}
        {item.requires ? <Chip tone="warn">{`needs ${item.requires}`}</Chip> : null}
        {item.interfaces.map((iface) => (
          <Chip key={iface} tone="neutral" className="font-mono">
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
    </Tile>
  );
}
