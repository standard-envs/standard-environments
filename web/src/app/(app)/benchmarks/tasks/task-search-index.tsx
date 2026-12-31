"use client";

import { BenchmarkSections } from "@/components/benchmark-sections";
import { ResultLine } from "@/components/result-line";
import { SearchFacetFilterBar, TaskSearchResultCard } from "@/components/search";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { TileGrid } from "@/components/ui/tile-grid";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useDataset } from "@/data/hooks";
import type { TaskHit } from "@/data/search-v2-client";
import { useRankedTaskSearch } from "@/data/search-v2-hooks";
import { hasAnySearchV2Filter, SEARCH_FACET_SEEDS, taxonomyFacetLabels } from "@/data/search-v2-url";
import { useZeroRankedTasks } from "@/data/search-v2-zero";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { accessFailure } from "@/lib/benchmark-query";
import { useIdentity } from "@/lib/identity";
import { useMarkContent } from "@/lib/page-reads";

import { KeywordSearch, useBenchmarkFilters } from "../benchmark-filters";

/** Read the benchmark header only while searching a specific publication. */
function BenchmarkScope({ datasetId, viewer }: { datasetId: string; viewer: string }) {
  const header = useDataset(datasetId, viewer);
  const name = header.data && !accessFailure(header.error) ? prettyBenchmarkName(header.data) : datasetId;
  return <Chip tone="accent" className="max-w-full whitespace-normal wrap-anywhere">Benchmark: {name}</Chip>;
}

interface ResultsProps {
  ranked: ReturnType<typeof useRankedTaskSearch>;
  onSelectBenchmark?: (id: string) => void;
}

/** Hydrate signed-in hits without exposing a pending or withdrawn row from the search response. */
function SignedInResults({ viewer, ...props }: ResultsProps & { viewer: string }) {
  const { ranked } = props;
  const display = useZeroRankedTasks(viewer, ranked.items);
  if (display.status === "pending") return <p className="text-sm text-muted">Loading tasks…</p>;
  const items = display.status === "unavailable" ? ranked.items : display.items;
  let total: number | undefined = ranked.total;
  if (display.status === "withdrawn") {
    total = ranked.hasNextPage ? undefined : items.length;
  }
  return <TaskResults {...props} items={items} total={total} />;
}

/** Keep the next page reachable even when every loaded result has been withdrawn. */
function TaskResults({ ranked, onSelectBenchmark, items, total }: ResultsProps & {
  items: readonly TaskHit[];
  total: number | undefined;
}) {
  useMarkContent(true);
  return (
    <>
      {total !== undefined ? <ResultLine count={`${total} ${total === 1 ? "task" : "tasks"} found`} /> : null}
      {items.length ? (
        <TileGrid>
          {items.map(/** Link a task to its workbench and offer its publication as a scope or destination. */ (hit) => (
            <TaskSearchResultCard
              key={hit.task_id}
              hit={hit}
              taskHref={`/tasks/${encodeURIComponent(hit.task_id)}`}
              benchmarkHref={!onSelectBenchmark && hit.benchmark_id ? `/benchmarks/${encodeURIComponent(hit.benchmark_id)}` : undefined}
              onSelectBenchmark={onSelectBenchmark}
            />
          ))}
        </TileGrid>
      ) : (
        <p className="text-sm text-muted">
          {ranked.hasNextPage ? "No visible tasks on the loaded pages." : "No tasks match this search."}
        </p>
      )}
      {ranked.hasNextPage ? (
        <div className="flex justify-center">
          <Button type="button" disabled={ranked.isFetching}
            onClick={/** Request the next ranked page. */ () => void ranked.fetchNextPage()}>
            {ranked.isFetchingNextPage ? "Loading…" : "Load more tasks"}
          </Button>
        </div>
      ) : null}
    </>
  );
}

/** Search tasks by keyword, publication and facets, leaving the unfiltered catalog idle. */
export function TaskSearchIndex() {
  const { identity } = useIdentity();
  const { urlState, updateUrlState, search } = useBenchmarkFilters();
  const { q, datasetId, filters } = urlState;
  const active = Boolean(datasetId || /[\p{L}\p{N}]/u.test(q) || hasAnySearchV2Filter(filters));
  const ranked = useRankedTaskSearch(identity.userId, urlState, active);
  const onSelectBenchmark = datasetId ? undefined : /** Scope the current search to this publication. */ (id: string) => updateUrlState({ datasetId: id });
  useMarkContent(!active);

  return (
    <div className="h-full overflow-y-auto" data-docs-target="benchmarks-tasks" tabIndex={-1}>
      <WorkspaceHeader title="Task Search"
        description="Search individual evaluation tasks by keyword, apps, named MCP servers, taxonomy, difficulty, and measured runtime."
        actions={<BenchmarkSections current="tasks" search={search} />} />
      <div className="mx-auto max-w-5xl space-y-4 p-5">
        {datasetId ? (
          <div className="flex flex-wrap items-center gap-2">
            <BenchmarkScope datasetId={datasetId} viewer={identity.userId} />
            <button type="button" className="text-xs font-medium text-accent hover:underline"
              onClick={/** Keep the selection when removing scope. */ () => updateUrlState({ datasetId: null })}>
              Search all benchmarks
            </button>
          </div>
        ) : null}
        <KeywordSearch label="Search tasks" value={q} resetKey={q}
          onChange={/** Commit the debounced keyword. */ (q) => updateUrlState({ q })} />
        <SearchFacetFilterBar value={filters} facets={ranked.facets} labels={taxonomyFacetLabels()}
          seedOptions={SEARCH_FACET_SEEDS} allowCustomAxes={["apps", "mcps"]}
          onChange={/** Update all facet axes together. */ (filters) => updateUrlState({ filters })} />
        {!active ? <p className="text-sm text-muted">Enter a keyword or choose a filter to search tasks.</p> : null}
        {active && ranked.cursorResetNotice ? (
          <div role="status" className="flex items-center justify-between gap-2 rounded-md border border-warn bg-warn-dim px-3 py-2 text-xs text-warn">
            Results updated; restarted from page 1.
            <button type="button" className="font-medium text-accent underline" onClick={ranked.dismissCursorResetNotice}>Dismiss</button>
          </div>
        ) : null}
        {active && (ranked.error || ranked.isUnavailable) ? (
          <div role="alert" className="flex items-center justify-between gap-2 rounded-md border border-err bg-err-dim px-3 py-2 text-xs text-err">
            {ranked.isUnavailable ? "Task search is temporarily unavailable while the search index reloads." : ranked.error?.message}
            <button type="button" className="font-medium text-accent underline" disabled={ranked.isFetching}
              onClick={/** Retry this selection. */ () => void ranked.refetch()}>Retry</button>
          </div>
        ) : null}
        {active && ranked.isPending && !ranked.isUnavailable ? <p className="text-sm text-muted">Loading tasks…</p> : null}
        {active && ranked.data && !ranked.isUnavailable ? (
          identity.userId && ranked.items.length ? (
            <SignedInResults viewer={identity.userId} ranked={ranked} onSelectBenchmark={onSelectBenchmark} />
          ) : (
            <TaskResults ranked={ranked} items={ranked.items} total={ranked.total} onSelectBenchmark={onSelectBenchmark} />
          )
        ) : null}
      </div>
    </div>
  );
}
