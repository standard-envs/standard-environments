"use client";

import Link from "next/link";
import { useState } from "react";

import { StateChip } from "@/components/state-chip";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { DERIVED_CORPUS_ID } from "@/data/dataset-client";
import { useCorpusTasks, useDataset } from "@/data/hooks";
import { useIdentity } from "@/lib/identity";

const PAGE_SIZE = 50;

/**
 * One dataset and every task in it (SPEC §7.1).
 *
 * "They all need to be listed" is discharged here: the whole corpus, paged, with
 * a truthful count beside it. Search and domain are the *server's* filters
 * (`routers/tasks.py` `q` / `domain`), never a client-side pass — a filter that
 * disagreed with `total` would make the count a lie.
 */
export function DatasetDetail({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  const [search, setSearch] = useState("");
  const [domain, setDomain] = useState("");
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
  const tasks = useCorpusTasks(identity.userId, {
    ...(search ? { q: search } : {}),
    ...(domain ? { domain } : {}),
    offset,
    limit: PAGE_SIZE,
  });

  const page = tasks.data;
  const shown = page ? page.items.length : 0;
  const window = page && shown > 0 ? `${page.offset + 1}–${page.offset + shown}` : "0";

  return (
    <div className="h-full overflow-y-auto">
      <header className="flex h-[37px] items-center gap-2.5 border-b border-border bg-panel px-3.5">
        <Link href="/datasets" className="section-label hover:text-muted">
          Datasets
        </Link>
        <span className="text-faint">/</span>
        <b className="font-mono text-[12.5px] font-medium">
          {dataset.data ? `${dataset.data.org}/${dataset.data.name}` : datasetId}
        </b>
        {dataset.data?.version ? <Chip>v{dataset.data.version}</Chip> : null}
        {datasetId === DERIVED_CORPUS_ID ? <Chip tone="warn">derived</Chip> : null}
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          {page ? `${window} of ${page.total}` : "—"}
        </span>
      </header>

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
        <label className="grid gap-1 font-mono text-[11px] text-faint">
          Domain
          <input
            className="rounded border border-border bg-elev px-2 py-1 text-[12px] text-text"
            value={domain}
            placeholder="exact match"
            onChange={(event) => filter({ domain: event.target.value })}
          />
        </label>
        <div className="flex-1" />
        <span className="font-mono text-[11px] text-faint">
          filtered server-side
        </span>
      </div>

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
                {["Task", "Domain", "Difficulty", "Apps", "Digest", ""].map(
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
                        <StateChip state={task.state} />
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
