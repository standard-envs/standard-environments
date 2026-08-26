"use client";

import Link from "next/link";
import { useState } from "react";

import { StateChip } from "@/components/state-chip";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { DERIVED_CORPUS_ID, type DatasetSummary } from "@/data/dataset-client";
import {
  useBenchmarkSectorFacets,
  useBenchmarkTaskNames,
  useCorpusTasks,
  useDataset,
} from "@/data/hooks";
import { useIdentity } from "@/lib/identity";
import { cn } from "@/lib/utils";

import { BenchmarkResults } from "./benchmark-results";

const PAGE_SIZE = 50;

/**
 * The live wire already qualifies `name` with its own org prefix (see the
 * matching helper in `benchmarks-index.tsx`), so `name` is shown as-is when
 * it already contains a `/` rather than prepending `org` a second time.
 */
function qualifiedSlug(dataset: DatasetSummary): string {
  return dataset.name.includes("/") ? dataset.name : `${dataset.org}/${dataset.name}`;
}

type View = "tasks" | "results";

/** Stable identity, so it never re-triggers a render as a changed prop. */
const EMPTY_MEMBERSHIP: ReadonlySet<string> = new Set();

/**
 * One benchmark, its own sector breakdown, and every task in it.
 *
 * "They all need to be listed" is discharged here: the benchmark's own
 * corpus, paged, with a truthful count beside it. Search and sector are the
 * *server's* filters (`routers/tasks.py` `q` / `domain`), never a client-side
 * pass — a filter that disagreed with `total` would make the count a lie.
 * `dataset_id` scopes both the task list and the sector tally to this
 * benchmark alone — no other benchmark's tasks or counts ever appear here.
 * The derived corpus row (`DERIVED_CORPUS_ID`) has no real dataset id to
 * scope by; it already *is* the whole corpus, so it is left unscoped.
 *
 * `initialSector` arrives from the index's `?sector=` link, resolved in the
 * server component rather than through `useSearchParams`, which would drag a
 * Suspense boundary in for one string.
 */
export function BenchmarkDetail({
  datasetId,
  initialSector = "",
}: {
  datasetId: string;
  initialSector?: string;
}) {
  const { identity } = useIdentity();
  const [view, setView] = useState<View>("tasks");
  const [search, setSearch] = useState("");
  const [domain, setDomain] = useState(initialSector);
  const [offset, setOffset] = useState(0);

  /**
   * Every filter change returns to the first page. A narrower filter can leave
   * the current offset past the end of the result, which renders an empty page
   * beside a non-zero total and no obvious way back.
   */
  function filter(next: { search?: string; domain?: string }) {
    if (next.search !== undefined) setSearch(next.search);
    if (next.domain !== undefined) setDomain(next.domain);
    setOffset(0);
  }

  const dataset = useDataset(datasetId, identity.userId);
  const sectors = useBenchmarkSectorFacets(datasetId, identity.userId);
  const tasks = useCorpusTasks(identity.userId, {
    ...(search ? { q: search } : {}),
    ...(domain ? { domain } : {}),
    ...(datasetId !== DERIVED_CORPUS_ID ? { datasetId } : {}),
    offset,
    limit: PAGE_SIZE,
  });
  const hasSectors = (sectors.data?.items.length ?? 0) > 0;

  /**
   * The benchmark's own membership, walked once the Results tab is opened.
   *
   * Not `tasks.data` above: that page is 50 rows wide and carries the user's
   * search and sector filters, so it is a view of membership rather than
   * membership itself — scoping runs by it would hide every trial whose task
   * sits on another page or outside the current filter.
   */
  const scoped = datasetId !== DERIVED_CORPUS_ID;
  const membership = useBenchmarkTaskNames(
    datasetId,
    identity.userId,
    view === "results" && scoped,
  );

  /**
   * `null` — the whole corpus — only for the derived row, which already is
   * the whole corpus and is left unscoped by the task list above for the
   * same reason. Every other benchmark scopes to its own task names, and an
   * unresolved walk scopes to the empty set, which matches nothing.
   */
  const resultsScope = scoped
    ? (membership.data?.names ?? EMPTY_MEMBERSHIP)
    : null;

  const page = tasks.data;
  const shown = page ? page.items.length : 0;
  const window = page && shown > 0 ? `${page.offset + 1}–${page.offset + shown}` : "0";

  return (
    <div className="h-full overflow-y-auto">
      <header className="flex h-[37px] items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <Link href="/benchmarks" className="section-label hover:text-muted">
          Benchmarks
        </Link>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">
          {dataset.data ? qualifiedSlug(dataset.data) : datasetId}
        </b>
        {dataset.data?.version ? <Chip>v{dataset.data.version}</Chip> : null}
        {datasetId === DERIVED_CORPUS_ID ? <Chip tone="warn">derived</Chip> : null}
        <div className="flex-1" />
        {/* The window count describes the task list; on Results the panel
            reports its own tally, and two counts at once read as a bug. */}
        {view === "tasks" ? (
          <span className="font-mono text-[11px] text-faint">
            {page ? `${window} of ${page.total}` : "—"}
          </span>
        ) : null}
      </header>

      {/* Tasks and Results are two views of the same benchmark, not two
          places. The runs used to live at a top-level `/bench` beside this
          page, which said the bench was its own thing rather than something
          every benchmark has. */}
      <div
        role="tablist"
        aria-label="Benchmark views"
        className="flex items-center gap-1 border-b border-border-soft px-3.5 py-1.5"
      >
        {(
          [
            ["tasks", "Tasks"],
            ["results", "Results"],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={view === id}
            onClick={() => setView(id)}
            className={cn(
              "rounded px-2 py-1 font-mono text-[11.5px]",
              view === id ? "bg-elev text-text" : "text-faint hover:text-muted",
            )}
          >
            {label}
          </button>
        ))}
      </div>

      {view === "results" ? (
        scoped && membership.isPending ? (
          <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
        ) : membership.error ? (
          /* An empty state here would read as "this benchmark has never been
             run", which is a different claim from "we could not read what it
             contains". */
          <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
            {membership.error.message}
          </p>
        ) : (
          <>
            {membership.data?.truncated ? (
              <p className="px-4 pt-3 font-mono text-[11px] text-faint">
                Membership walk hit its page cap; runs below may be incomplete.
              </p>
            ) : null}
            <BenchmarkResults taskNames={resultsScope} />
          </>
        )
      ) : (
      <>
      <div className="flex flex-wrap items-center gap-2 border-b border-border-soft px-3.5 py-2">
        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Search
          <input
            className="rounded border border-border bg-elev px-2 py-1 text-[12px] text-text"
            value={search}
            placeholder="title or name"
            onChange={(event) => filter({ search: event.target.value })}
          />
        </label>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          filtered server-side
        </span>
      </div>

      {/* A benchmark with no sector data (its tasks' `domain` is unset, or
          the walk found nothing) shows its tasks without the sector layer
          rather than a lone "all" chip that filters nothing. */}
      {hasSectors ? (
        <div
          className="flex flex-wrap items-center gap-1.5 border-b border-border-soft px-3.5 py-2"
          role="group"
          aria-label="Sectors"
        >
          <span className="section-label mr-1">Sector</span>
          <button type="button" onClick={() => filter({ domain: "" })}>
            <Chip tone={domain === "" ? "accent" : "neutral"}>
              all · {sectors.data?.total ?? "—"}
            </Chip>
          </button>
          {sectors.data?.items.map((sector) => (
            <button
              key={sector.sector}
              type="button"
              aria-pressed={domain === sector.sector}
              onClick={() =>
                filter({ domain: domain === sector.sector ? "" : sector.sector })
              }
            >
              <Chip tone={domain === sector.sector ? "accent" : "neutral"}>
                {sector.sector} · {sector.taskCount}
              </Chip>
            </button>
          ))}
        </div>
      ) : null}

      {tasks.isPending ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">loading…</p>
      ) : tasks.error ? (
        <p role="alert" className="p-4 font-mono text-[11.5px] text-err">
          {tasks.error.message}
        </p>
      ) : shown === 0 ? (
        <p className="p-4 font-mono text-[11.5px] text-faint">
          No tasks match this filter.
        </p>
      ) : (
        <>
          <table className="w-full border-collapse text-[12.5px]">
            <thead>
              <tr className="border-b border-border-soft text-left">
                {["Task", "Sector", "Difficulty", "Apps", "Digest", ""].map(
                  (heading, index) => (
                    <th
                      key={heading || `actions-${index}`}
                      className="section-label px-3.5 py-2 font-semibold"
                    >
                      {heading}
                    </th>
                  ),
                )}
              </tr>
            </thead>
            <tbody>
              {page?.items.map((task) => (
                <tr
                  key={task.id}
                  className="border-b border-border-soft hover:bg-elev"
                >
                  <td className="px-3.5 py-2.5">
                    <Link href={`/tasks/${task.id}/inspect`} className="block">
                      <span className="font-mono text-[12px] text-faint">
                        {task.org}/
                      </span>
                      <span className="font-mono text-[12.5px] font-medium">
                        {task.name}
                      </span>
                      <span className="ml-2 font-mono text-[10.5px] text-faint">
                        v{task.version}
                      </span>
                      <div className="mt-0.5 flex items-center gap-2 text-[12px] text-muted">
                        {task.title}
                        <StateChip state={task.state} provenance={task.provenance} />
                      </div>
                    </Link>
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.domain}
                  </td>
                  <td className="px-3.5 py-2.5 font-mono text-[11.5px] text-muted">
                    {task.difficulty ?? <span className="text-faint">—</span>}
                  </td>
                  <td className="px-3.5 py-2.5">
                    <span className="flex flex-wrap gap-1">
                      {task.appSlugs.length === 0 ? (
                        <span className="font-mono text-[11px] text-faint">—</span>
                      ) : (
                        task.appSlugs.map((slug) => <Chip key={slug}>{slug}</Chip>)
                      )}
                    </span>
                  </td>
                  <td
                    className="px-3.5 py-2.5 font-mono text-[11px] text-faint"
                    title={task.digest}
                  >
                    {task.digest.slice(0, 13)}…
                  </td>
                  <td className="px-3.5 py-2.5">
                    <span className="flex gap-1.5">
                      <Link href={`/tasks/${task.id}/inspect`}>
                        <Button size="sm">Inspect</Button>
                      </Link>
                      <Link href={`/tasks/${task.id}`}>
                        <Button size="sm" variant="ghost">
                          Run
                        </Button>
                      </Link>
                    </span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          <nav
            aria-label="Corpus pages"
            className="flex items-center justify-end gap-2 border-b border-border-soft px-3.5 py-2"
          >
            <Button
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            >
              Previous page
            </Button>
            <Button
              disabled={!page || page.offset + shown >= page.total}
              onClick={() => setOffset(offset + PAGE_SIZE)}
            >
              Next page
            </Button>
          </nav>
        </>
      )}
      </>
      )}

      {/* Provenance is a fact about the publication, not about either view of
          it, so it sits outside the tab conditional and renders under both.
          It was briefly inside the Tasks branch, which hid the licence and
          upstream from anyone reading the runs. */}
      {dataset.data ? (
        <dl className="grid max-w-2xl grid-cols-[150px_1fr] gap-x-3 gap-y-1 p-3.5 font-mono text-[11.5px]">
          <dt className="text-faint">licence</dt>
          <dd>{dataset.data.provenance.licenseExpression}</dd>
          <dt className="text-faint">licence source</dt>
          <dd>{dataset.data.provenance.licenseSource ?? "—"}</dd>
          <dt className="text-faint">upstream</dt>
          <dd className="break-all">{dataset.data.provenance.sourceUpstream}</dd>
          <dt className="text-faint">source revision</dt>
          <dd className="break-all">
            {dataset.data.provenance.sourceRevisionKind}{" "}
            {dataset.data.provenance.sourceRevisionValue}
          </dd>
          <dt className="text-faint">converter</dt>
          <dd>
            {dataset.data.provenance.converterName}{" "}
            {dataset.data.provenance.converterVersion}
          </dd>
          <dt className="text-faint">harbor</dt>
          <dd>{dataset.data.provenance.harborVersion}</dd>
        </dl>
      ) : dataset.isPending ? null : (
        <UnavailablePanel endpoint={`GET /datasets/${datasetId}`}>
          The publication&apos;s provenance — licence, upstream, source revision,
          converter, and Harbor version — would appear here. Membership order,
          step counts, and per-task bundle paths live behind{" "}
          <code>GET /datasets/{"{id}"}/tasks</code> and are why this table lists
          the corpus by provenance rather than by dataset id.
        </UnavailablePanel>
      )}
    </div>
  );
}
