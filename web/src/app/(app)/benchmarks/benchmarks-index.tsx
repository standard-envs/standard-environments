"use client";

import { BUILDING_PAGE } from "@/data/custom-benchmark-leaderboard";
import { LeaderboardGrouping } from "@/components/leaderboard-model-groups";
import { effortLabel } from "@/lib/effort-label";

import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { accessFailure } from "@/lib/benchmark-cache/provider";

import { configurationModelLabel } from "@/lib/self-hosted";
import { leaderboardRetainedCostLabel } from "@/lib/retained-metrics";

import Link from "next/link";
import { useMemo, useRef, useState, useSyncExternalStore } from "react";

import { BenchmarkSections } from "@/components/benchmark-sections";
import { FourRowScroll } from "@/components/four-row-scroll";
import { AnalyzeButton } from "@/components/analyze-control";
import { IncompleteRoundProgress, contributorsText, heldRound, progressActionKey } from "@/components/round-completion";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  DERIVED_CORPUS_ID,
  knownLicense,
  type DatasetLeaderboardProgress,
  type DatasetSummary,
} from "@/data/dataset-client";
import {
  useDatasetFacets,
  useDatasetLeaderboard,
  useDatasets,
} from "@/data/hooks";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { queryView, useMarkContent } from "@/lib/page-reads";
import { formatSeconds, formatViewerDate } from "@/lib/utils";

import { BenchmarkFilters, useBenchmarkFilters } from "./benchmark-filters";
import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { ScoresStatus } from "@/components/scores-status";

import { CampaignStart, startableBenchmarks } from "./campaign-start";

/** No subscription: the address is read once, when the page opens. */
const noSubscription = () => () => undefined;

/** Whether the page was opened to start a campaign, as the Campaigns tab links it. */
const startLinked = () => new URLSearchParams(window.location.search).get("campaign") === "start";

/**
 * Benchmarks — the front door of the hierarchy. One card per BENCHMARK.
 *
 * This used to group by domain at the top level: every benchmark appeared
 * once per domain its tasks covered, next to a *global* domain tally
 * (`GET /tasks/facets?field=domain`) that had no idea which benchmark the row
 * was under. Pairing a global count against a per-benchmark row is how
 * "Investment Banking · 160" ended up next to a 14-task benchmark — the 160
 * belonged to whichever benchmark actually owned that domain, not the one on
 * screen. A taxonomy breakdown is a fact about one benchmark, so it now lives
 * one click away at `/benchmarks/[id]`, computed from that benchmark's own
 * tasks only.
 */
export function BenchmarksIndex() {
  const { identity } = useIdentity();
  const { filters, update } = useBenchmarkFilters();
  const benchmarks = useDatasets(identity.userId, filters);
  const facets = useDatasetFacets(identity.userId, filters);
  const filtered = Boolean(filters.q || filters.domain?.length || filters.capability?.length || filters.category);
  const rows = benchmarks.data?.items;
  // Review finding shown invalid: `page_load` times content on screen, so a failed list marks nothing, as on every page; the failure is in `api_request`'s status.
  const view = queryView(benchmarks, { keepsData: (error) => !accessFailure(error) });
  useMarkContent(view === "content");
  const derived = rows?.some((row) => row.derived) ?? false;
  const startable = useMemo(() => startableBenchmarks(rows), [rows]);
  const linkedStart = useSyncExternalStore(noSubscription, startLinked, () => false);
  const [startFor, setStartFor] = useState<string | null>(null);
  const [startClosed, setStartClosed] = useState(false);
  const [startLaunching, setStartLaunching] = useState(false);
  const startOpen = startFor !== null || (linkedStart && !startClosed);

  return (
    <div className="h-full overflow-y-auto">
      <WorkspaceHeader
        title="Benchmark Library"
        description="Published benchmark suites, their sectors, task inventory, and live run history."
        actions={
          <span className="font-mono text-[11px] text-faint">
            {benchmarks.data ? `${benchmarks.data.total} benchmarks${filtered ? " found" : ""}` : "—"}
          </span>
        }
      />

      <div className="mx-auto max-w-5xl p-5">
        {startOpen ? (
          <CampaignStart
            key={startFor}
            benchmarks={startable}
            devUserId={identity.userId}
            initialSection="library"
            initialId={startFor ?? ""}
            launching={startLaunching}
            onLaunchingChange={setStartLaunching}
            onClose={() => {
              setStartFor(null);
              setStartClosed(true);
            }}
          />
        ) : (
          <div className="mt-3 flex flex-wrap items-center gap-3">
            <Button type="button" variant="primary" onClick={() => setStartFor("")}>Start A Campaign</Button>
            <BenchmarkSections current="library" />
          </div>
        )}

        <BenchmarkFilters filters={filters} update={update} facets={facets.data} facetsLoading={facets.isPending} />
        {facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {view === "content" ? <BenchmarkFreshness query={benchmarks} /> : null}
        {view === "failed" ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {benchmarks.error?.message}
          </p>
        ) : !rows ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">loading…</p>
        ) : rows.length === 0 ? (
          <p className="mt-5 font-mono text-[11.5px] text-faint">
            {filtered ? "No benchmarks match these filters. Try a broader keyword or clear filters." : "No published benchmarks are visible."}
          </p>
        ) : (
          <div className="mt-5 flex flex-col gap-3">
            {rows.map((benchmark) => (
              <BenchmarkCard
                key={benchmark.id}
                benchmark={benchmark}
                onStartCampaign={setStartFor}
                startHeld={startLaunching}
              />
            ))}
          </div>
        )}

        {derived ? (
          <UnavailablePanel endpoint="GET /datasets">
            The benchmark below is derived from the task index, so its name,
            version, licence, and source revision are blank. This endpoint would
            list the canonical publications themselves, provenance included.
          </UnavailablePanel>
        ) : null}
      </div>
    </div>
  );
}

/**
 * The source/name slug line. `name` is shown as-is when it is already
 * `org`-qualified (the live shape above) rather than prepending `org` a
 * second time, which would read "gair/gair/agencybench".
 */
function slugLine(benchmark: DatasetSummary): string {
  const qualified = benchmark.name.includes("/")
    ? benchmark.name
    : `${benchmark.org}/${benchmark.name}`;
  return benchmark.version ? `${qualified} · v${benchmark.version}` : qualified;
}

/** `Published Jun 18, 2026`, on the viewer's own calendar day; `timeZone` is for tests. */
export function publishedLine(value: string, timeZone?: string): string {
  const date = new Date(value);
  return `Published ${new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone,
  }).format(date)}`;
}

/** One benchmark's card: its summary, Start A Campaign unless it is derived, and its leaderboard. */
function BenchmarkCard({
  benchmark,
  onStartCampaign,
  startHeld,
}: {
  benchmark: DatasetSummary;
  onStartCampaign: (datasetId: string) => void;
  startHeld: boolean;
}) {
  const license = knownLicense(benchmark.licenseExpression);
  const [showLeaderboard, setShowLeaderboard] = useState(false);
  return (
    <article className="surface-card group relative overflow-hidden transition-all before:absolute before:inset-y-0 before:left-0 before:w-[3px] before:bg-gradient-to-b before:from-accent before:to-transparent hover:border-accent/55">
      <Link
        href={`/benchmarks/${encodeURIComponent(benchmark.id)}`}
        className="flex flex-col gap-2 p-5 pl-6 hover:bg-elev"
      >
      <div className="flex items-start justify-between gap-2">
        <h2 className="text-[16px] font-semibold tracking-[-0.02em] transition-colors group-hover:text-accent">
          {prettyBenchmarkName(benchmark)}
        </h2>
        <div className="flex items-center gap-1.5">
          {license ? <Chip tone="neutral">{license}</Chip> : null}
          {benchmark.derived ? <Chip tone="warn">derived</Chip> : null}
        </div>
      </div>

      <span className="block font-mono text-[11px] text-faint">
        {slugLine(benchmark)}
      </span>

      <span className="font-mono text-[11px] font-medium text-muted">
        {benchmark.matchingTaskCount != null ? `${benchmark.matchingTaskCount} matching tasks · ` : ""}{benchmark.taskCount} tasks{benchmark.matchingTaskCount != null ? " total" : ""}
      </span>

      <span className="font-mono text-[11px] font-medium text-accent">
        {benchmark.scoredRunCount} scored runs
      </span>

      {benchmark.sourcePublishedAt ? (
        <span className="font-mono text-[10.5px] text-faint">
          {publishedLine(benchmark.sourcePublishedAt)}
        </span>
      ) : null}

      {benchmark.description ? (
        <p className="text-[12px] leading-relaxed text-muted">
          {benchmark.description}
        </p>
      ) : (
        <p className="text-[12px] italic text-faint">No description yet.</p>
      )}
      </Link>
      {benchmark.id !== DERIVED_CORPUS_ID ? (
        <>
          {benchmark.derived ? null : (
            <button
              type="button"
              className="w-full border-t border-border-soft px-6 py-2 text-left font-mono text-[11px] font-medium text-muted hover:bg-elev"
              disabled={startHeld}
              onClick={() => onStartCampaign(benchmark.id)}
            >
              Start A Campaign
            </button>
          )}
          <button
            type="button"
            className="w-full border-t border-border-soft px-6 py-2 text-left font-mono text-[11px] font-medium text-accent hover:bg-elev"
            aria-expanded={showLeaderboard}
            onClick={() => setShowLeaderboard((shown) => !shown)}
          >
            {showLeaderboard ? "Hide leaderboard" : "Show leaderboard"}
          </button>
          {showLeaderboard ? (
            <BenchmarkLeaderboard datasetId={benchmark.id} />
          ) : null}
        </>
      ) : null}
    </article>
  );
}

/** Let dataset setup editability govern personal settings; public edits still require an admin. */
function BenchmarkLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  return (
    <div className="border-t border-border-soft px-5 py-4 font-mono text-[11px]">
      <p className="mb-3 text-faint">
        Each completed round uses one score per task and ranks by its mean score.
      </p>
      <LeaderboardGrouping benchmarkId={datasetId} devUserId={identity.userId} ownerKind="dataset" isAdmin={capabilitiesFor(identity).isAdmin} standard={<CompleteSnapshotLeaderboard datasetId={datasetId} />} />
    </div>
  );
}

/** The incomplete round the card shows, at its place among the incomplete rounds. */
interface ShownRound {
  readonly progress: DatasetLeaderboardProgress;
  readonly offset: number;
  readonly total: number;
}

/** A Library benchmark's completed rounds and its incomplete-round card, which keeps a held round wherever a re-read puts it. */
function CompleteSnapshotLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  const canAnalyze = capabilitiesFor(identity).canWrite;
  const [incompleteOffset, setIncompleteOffset] = useState(0);
  const [missingOffset, setMissingOffset] = useState(0);
  const [incompleteRoundKey, setIncompleteRoundKey] = useState<string | null>(null);
  // The round a Complete-round action holds; reads send its key, so a reorder still finds it.
  const [heldCopy, hold] = useState<ShownRound | null>(null);
  const pagedWhileHeld = useRef(false);
  const missingPageSize = 20;
  const leaderboard = useDatasetLeaderboard(datasetId, identity.userId, true, {
    limit: 500,
    offset: 0,
    incompleteOffset,
    missingLimit: missingPageSize,
    missingOffset,
    ...(heldCopy?.progress.roundKey ? { heldRound: heldCopy.progress.roundKey } : {}),
  }, true);
  const page = leaderboard.data;
  const live: ShownRound[] = page?.nearestIncompleteRound
    ? [{ progress: page.nearestIncompleteRound, offset: page.incompleteRoundOffset, total: page.incompleteRoundTotal }]
    : [];
  const held = heldRound(live, heldCopy, (entry) => progressActionKey(entry.progress, entry.offset));
  const heldGone = held !== null && held.index < 0;
  const shownRound = held?.round ?? live[0];
  const returnedRoundKey = page?.nearestIncompleteRound
    ? `${page.nearestIncompleteRound.configuration.digest}:${page.nearestIncompleteRound.roundNumber}`
    : null;
  // Keep the latest live offset on heldCopy when a wake moves the held round so
  // Next and Cancel after a later completion still land on the offset it vacated.
  // Review finding (sync heldCopy in useEffect) shown invalid: render-time adjustment matches
  // lines 319-322 and commits once without painting a stale offset, avoiding an extra commit.
  if (
    page
    && held
    && !heldGone
    && heldCopy
    && shownRound
    && !leaderboard.progressPending
    && !leaderboard.progressPlaceholder
    && !leaderboard.progressError
    && shownRound.offset !== heldCopy.offset
  ) {
    hold(shownRound);
  }
  // Skipped while a round is held, and after release until the unheld page's own read answers,
  // since the held page in its place carries the held round's offset.
  if (page && !held && !leaderboard.progressPending && !leaderboard.progressPlaceholder && !leaderboard.progressError) {
    const offsetChanged = page.incompleteRoundOffset !== incompleteOffset;
    const roundChanged = incompleteRoundKey !== null && returnedRoundKey !== incompleteRoundKey;
    const progress = page.nearestIncompleteRound;
    const maxMissingOffset = progress && progress.missingTaskTotal > 0
      ? Math.floor((progress.missingTaskTotal - 1) / progress.missingTaskLimit)
        * progress.missingTaskLimit
      : 0;
    if (offsetChanged) setIncompleteOffset(page.incompleteRoundOffset);
    if (offsetChanged || roundChanged) setMissingOffset(0);
    else if (missingOffset > maxMissingOffset) setMissingOffset(maxMissingOffset);
    if (returnedRoundKey !== incompleteRoundKey) setIncompleteRoundKey(returnedRoundKey);
  }
  if (leaderboard.isPending) {
    return <p className="mb-4 py-3 text-faint">Loading leaderboard…</p>;
  }
  if (leaderboard.error && (!page || accessFailure(leaderboard.error))) {
    return <p role="alert" className="mb-4 py-3 text-err">{leaderboard.error.message}</p>;
  }
  if (!page) {
    return <p className="mb-4 py-3 text-faint">Leaderboard unavailable.</p>;
  }
  if (page.building) {
    return <p role="status" className="mb-4 py-3 text-faint">{BUILDING_PAGE}</p>;
  }
  const shown = page.items.length;
  return (
    <>
      <section aria-label="Completed benchmark rounds" className="mb-6">
      <h3 className="mb-2 text-faint">Completed benchmark rounds</h3>
      <BenchmarkFreshness query={leaderboard} />
      <ScoresStatus updating={page.scoresUpdating ?? false} stale={page.scoresStale ?? false} />
      {shown > 0 ? (
        <div>
          {shown < page.total ? (
            <p className="mb-2 text-faint">
              Showing the top {shown.toLocaleString()} of {page.total.toLocaleString()} completed rounds inline.
            </p>
          ) : null}
          <FourRowScroll label="Benchmark leaderboard rounds">
          <table aria-label="Benchmark leaderboard" className="w-full text-left">
            <thead className="sticky top-0 z-10 bg-panel text-faint">
              <tr>
                {["Mean score", "Model", "Harness", "Reasoning", "Judge", "Options", "Round", "Contributors", "Attempts", "Evidence", "Cost", "Runtime", "Completed", "Analysis"].map((heading) => (
                  <th key={heading} className="px-2 py-1 font-normal">{heading}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {page.items.map((row, index) => {
                // Tasks that reported cost, kept beside the label: a fully recorded total carries no "· partial",
                // so this suffix (like the time column's) is the only sign some tasks reported none.
                const costCoverage = `${row.costCoveredTasks}/${row.taskCount}`;
                const runtimeCoverage = `${row.runtimeCoveredTasks}/${row.taskCount}`;
                const extraAttempts = row.attemptCount - row.taskCount;
                const options = optionsText(row.configuration.agentOptions);
                return (
                  <tr key={row.roundId ?? `${row.configuration.digest}-${row.roundNumber}-${index}`} className="border-t border-border-soft" title={row.configuration.digest}>
                    <td className="px-2 py-2 text-ok">{row.score.toFixed(3)}</td>
                    <td className="px-2 py-2">
                      {configurationModelLabel(row.configuration.modelProvider, row.configuration.modelName)}
                      {row.configuration.modelQuantization ? ` · ${row.configuration.modelQuantization}` : ""}
                      {frozenSuffix(row.configuration)}
                    </td>
                    <td className="px-2 py-2">{row.configuration.harness} {row.configuration.harnessVersion}</td>
                    <td className="px-2 py-2">{effortLabel(row.configuration)}</td>
                    <td className="px-2 py-2">
                      {judgesText(row.configuration.judges)}
                    </td>
                    <td className="px-2 py-2">{options}</td>
                    <td className="px-2 py-2" title="Recomputed from currently eligible trials">#{row.roundNumber}</td>
                    <td className="px-2 py-2">{contributorsText(row.contributors)}</td>
                    <td className="px-2 py-2">{extraAttempts > 0 ? `${row.attemptCount} (${extraAttempts} extra attempts)` : row.attemptCount}</td>
                    <td className="px-2 py-2">
                      {row.importedTaskCount === 0 ? "attested" : `${row.importedTaskCount}/${row.taskCount} imported`}
                      {row.olderVersionTaskCount > 0 ? ` · ${row.olderVersionTaskCount}/${row.taskCount} on an older task version` : ""}
                    </td>
                    <td className="px-2 py-2" title={row.retainedMetrics?.pricing_basis ?? `${costCoverage} tasks reported cost`}>
                      {leaderboardRetainedCostLabel(row.costUsd, row.retainedMetrics)} · {costCoverage}
                    </td>
                    <td className="px-2 py-2" title={`${runtimeCoverage} tasks reported runtime`}>
                      {formatSeconds(row.runtimeSeconds)} · {runtimeCoverage}
                    </td>
                    <td className="whitespace-nowrap px-2 py-2">{formatViewerDate(row.completedAt)}</td>
                    <td className="whitespace-nowrap px-2 py-2">
                      {row.latestAnalysisId ? (
                        <Link className="text-accent underline-offset-2 hover:underline" href={`/benchmarks/analyses/${row.latestAnalysisId}`}>
                          View analysis
                        </Link>
                      ) : canAnalyze && row.roundId ? null : "—"}
                      {/* Only contributors and admins may launch a round analysis. */}
                      {canAnalyze && row.roundId ? (
                        <AnalyzeButton target={{ kind: "round", roundId: row.roundId }} />
                      ) : null}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          </FourRowScroll>
        </div>
      ) : (
        <p className="py-2 text-faint">No completed benchmark rounds yet.</p>
      )}
      </section>
      {leaderboard.progressPending && <p role="status">Loading round progress…</p>}
      {leaderboard.progressError && <p role="status">Could not refresh round progress. <button onClick={() => void leaderboard.refreshProgress()}>Retry progress</button></p>}
      {shownRound ? (
        <IncompleteRoundProgress
          datasetId={datasetId}
          progress={shownRound.progress}
          incompleteRoundTotal={heldGone ? page.incompleteRoundTotal : shownRound.total}
          incompleteRoundOffset={heldGone && heldCopy ? heldCopy.offset : shownRound.offset}
          heldGone={heldGone}
          onIncompleteOffsetChange={(nextOffset) => {
            pagedWhileHeld.current = true;
            hold(null);
            setIncompleteOffset(nextOffset);
            setMissingOffset(0);
          }}
          onMissingOffsetChange={setMissingOffset}
          onBusyChange={(busy) => {
            if (busy) {
              pagedWhileHeld.current = false;
              hold(shownRound);
              return;
            }
            const paged = pagedWhileHeld.current;
            pagedWhileHeld.current = false;
            if (!paged && heldGone && heldCopy) {
              const targetOffset = Math.min(heldCopy.offset, Math.max(0, page.incompleteRoundTotal - 1));
              if (targetOffset !== incompleteOffset) {
                setIncompleteOffset(targetOffset);
                setMissingOffset(0);
              }
            }
            hold(null);
          }}
        />
      ) : null}
    </>
  );
}
