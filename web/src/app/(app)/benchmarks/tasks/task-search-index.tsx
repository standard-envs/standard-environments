"use client";

import { BenchmarkSections } from "@/components/benchmark-sections";
import { ResultLine } from "@/components/result-line";
import { SearchFacetFilterBar, TaskSearchResultCard } from "@/components/search";
import { Chip } from "@/components/ui/chip";
import { TileGrid } from "@/components/ui/tile-grid";
import { WorkspaceHeader } from "@/components/workspace-header";
import { useRankedTaskSearch } from "@/data/zero-ranked-search";
import { normalizeZeroSearchWords } from "@/data/zero-search-codec";
import { hasAnySearchV2Filter, SEARCH_FACET_SEEDS, taxonomyFacetLabels } from "@/data/search-v2-url";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { useIdentity } from "@/lib/identity";
import { useMarkContent } from "@/lib/page-reads";
import { taskPageHref } from "@/lib/task-links";

import { KeywordSearch, useBenchmarkFilters } from "../benchmark-filters";
import { RankedResults } from "../ranked-results";

/** Keep the next page reachable even when every loaded result has been withdrawn. */
function TaskResults({ ranked, onSelectBenchmark }: {
  ranked: ReturnType<typeof useRankedTaskSearch>;
  onSelectBenchmark?: (id: string) => void;
}) {
  const { items, total } = ranked;
  return (
    <RankedResults ranked={ranked} label="Load more tasks">
      {total !== undefined ? <ResultLine count={`${total} ${total === 1 ? "task" : "tasks"} found`} /> : null}
      {items.length ? (
        <TileGrid>
          {items.map(/** Link a task to its workbench and offer its publication as a scope or destination. */ (hit) => (
            <TaskSearchResultCard
              key={hit.task_id}
              hit={hit}
              taskHref={taskPageHref(hit.task_id)}
              benchmarkHref={!onSelectBenchmark && hit.benchmark_id ? `/benchmarks/${encodeURIComponent(hit.benchmark_id)}` : undefined}
              onSelectBenchmark={onSelectBenchmark}
            />
          ))}
        </TileGrid>
      ) : null}
      {items.length === 0 ? (
        <p className="text-sm text-muted">
          {ranked.hasNextPage ? "No visible tasks on the loaded pages." : "No tasks match this search."}
        </p>
      ) : null}
    </RankedResults>
  );
}

/** Search tasks by keyword, publication and facets, leaving the unfiltered catalog idle. */
export function TaskSearchIndex() {
  const { identity } = useIdentity();
  const { urlState, updateUrlState, search } = useBenchmarkFilters();
  const { q, datasetId, filters } = urlState;
  const active = Boolean(datasetId || normalizeZeroSearchWords(q).length || hasAnySearchV2Filter(filters));
  const ranked = useRankedTaskSearch(identity.userId, urlState, active);
  const onSelectBenchmark = datasetId ? undefined : /** Scope the current search to this publication. */ (id: string) => updateUrlState({ datasetId: id });
  useMarkContent(!active || (!ranked.isPending && !ranked.isUnavailable));

  return (
    <div className="h-full overflow-y-auto" data-docs-target="benchmarks-tasks" tabIndex={-1}>
      <WorkspaceHeader title="Task Search"
        description="Search individual evaluation tasks by keyword, apps, named MCP servers, taxonomy, difficulty, and measured runtime."
        actions={<BenchmarkSections current="tasks" search={search} />} />
      <div className="mx-auto max-w-5xl space-y-4 p-5">
        {datasetId ? (
          <div className="flex flex-wrap items-center gap-2">
            <Chip tone="accent" className="max-w-full whitespace-normal wrap-anywhere">
              Benchmark: {ranked.scope ? prettyBenchmarkName(ranked.scope) : datasetId}
            </Chip>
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
        {active ? <TaskResults ranked={ranked} onSelectBenchmark={onSelectBenchmark} /> : null}
      </div>
    </div>
  );
}
