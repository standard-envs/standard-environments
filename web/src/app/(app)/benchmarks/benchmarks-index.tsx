"use client";

import { LeaderboardGrouping } from "@/components/leaderboard-model-groups";

import { BenchmarkFreshness } from "@/components/benchmark-freshness";
import { accessFailure } from "@/lib/benchmark-cache/provider";

import { configurationModelLabel } from "@/lib/self-hosted";
import { retainedCostLabel } from "@/lib/retained-metrics";

import Link from "next/link";
import { useEffect, useMemo, useState, useSyncExternalStore } from "react";

import { FourRowScroll } from "@/components/four-row-scroll";
import { AnalyzeButton } from "@/components/analyze-control";
import { JudgeControls, useJudgeSetup } from "@/components/run-setup";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  DERIVED_CORPUS_ID,
  type DatasetLeaderboardContributor,
  type DatasetLeaderboardProgress,
  type CompletionJudge,
  type RoundCompletion,
  type RoundRegrade,
  knownLicense,
  type DatasetSummary,
  fetchRoundCompletion,
} from "@/data/dataset-client";
import { submitRunGroupBody } from "@/data/run-groups-client";
import {
  judgeConfigurationRefusal,
  judgeSelectionEnvironment,
} from "@/data/run-setup";
import { retryTrialGrading } from "@/data/trial-stream";
import {
  useDatasetFacets,
  useDatasetLeaderboard,
  useDatasets,
} from "@/data/hooks";
import { useSpendLimit } from "@/data/spend-limit-hooks";
import { prettyBenchmarkName } from "@/lib/benchmark-name";
import { capabilitiesFor, useIdentity } from "@/lib/identity";
import { spendLimitPlaceholder, spendLimitRefusal } from "@/lib/spend-limit";
import { formatSeconds, formatViewerDate } from "@/lib/utils";

import { BenchmarkFilters, useBenchmarkFilters } from "./benchmark-filters";
import { frozenSuffix, judgesText, optionsText } from "@/lib/leaderboard-format";
import { ScoresStatus } from "@/components/scores-status";

import { CampaignStart } from "./campaign-start";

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
  const derived = rows?.some((row) => row.derived) ?? false;
  const startable = useMemo(() => rows?.filter((row) => !row.derived && row.id !== DERIVED_CORPUS_ID) ?? [], [rows]);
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
            initialDatasetId={startFor ?? ""}
            launching={startLaunching}
            onLaunchingChange={setStartLaunching}
            onClose={() => {
              setStartFor(null);
              setStartClosed(true);
            }}
          />
        ) : (
          <p className="mt-3">
            <Button type="button" variant="primary" onClick={() => setStartFor("")}>Start A Campaign</Button>
          </p>
        )}

        <BenchmarkFilters filters={filters} update={update} facets={facets.data} facetsLoading={facets.isPending} />
        {facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {benchmarks.data && !accessFailure(benchmarks.error) ? <BenchmarkFreshness query={benchmarks} /> : null}
        {benchmarks.error && (!benchmarks.data || accessFailure(benchmarks.error)) ? (
          <p role="alert" className="mt-5 font-mono text-[11.5px] text-err">
            {benchmarks.error.message}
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

function CompleteSnapshotLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
  const canAnalyze = capabilitiesFor(identity).canWrite;
  const [incompleteOffset, setIncompleteOffset] = useState(0);
  const [missingOffset, setMissingOffset] = useState(0);
  const [incompleteRoundKey, setIncompleteRoundKey] = useState<string | null>(null);
  const missingPageSize = 20;
  const leaderboard = useDatasetLeaderboard(datasetId, identity.userId, true, {
    limit: 500,
    offset: 0,
    incompleteOffset,
    missingLimit: missingPageSize,
    missingOffset,
  }, true);
  const page = leaderboard.data;
  const returnedRoundKey = page?.nearestIncompleteRound
    ? `${page.nearestIncompleteRound.configuration.digest}:${page.nearestIncompleteRound.roundNumber}`
    : null;
  if (page && !leaderboard.progressPending && !leaderboard.progressError) {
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
                    <td className="px-2 py-2">{row.configuration.reasoningEffort}</td>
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
                      {retainedCostLabel(row.costUsd, row.retainedMetrics, "—")} · {costCoverage}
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
      {page.nearestIncompleteRound ? (
        <IncompleteRoundProgress
          datasetId={datasetId}
          progress={page.nearestIncompleteRound}
          incompleteRoundTotal={page.incompleteRoundTotal}
          incompleteRoundOffset={page.incompleteRoundOffset}
          onIncompleteOffsetChange={(nextOffset) => {
            setIncompleteOffset(nextOffset);
            setMissingOffset(0);
          }}
          onMissingOffsetChange={setMissingOffset}
        />
      ) : null}
    </>
  );
}

/** Each contributor with their task count, largest share first, as the API orders them. */
function contributorsText(contributors: readonly DatasetLeaderboardContributor[]): string {
  return contributors.map((share) => `${share.name} · ${share.taskCount}`).join(", ") || "—";
}

type CompletionPlan = {
  readonly missingTaskCount: number;
  readonly requests: readonly Record<string, unknown>[];
  readonly regrades: readonly RoundRegrade[];
};

type CompleteRoundState =
  | { readonly step: "idle" | "preparing" | "launching" }
  | {
      readonly step: "confirm";
      // Null while the round's own judge route refuses this caller (`refusal`).
      readonly plan: CompletionPlan | null;
      readonly refusal?: string;
      readonly changed?: boolean;
    }
  | {
      readonly step: "launched";
      readonly plan: CompletionPlan;
      readonly groupIds: readonly string[];
      readonly regradeFailures: readonly string[];
    }
  | { readonly step: "refused" | "failed"; readonly message: string };

/** "N task(s)" for a confirm or success line. */
function taskCount(count: number): string {
  return `${count} task${count === 1 ? "" : "s"}`;
}

/** Tasks one run-group request selects; the server leaves out tasks still running. */
function requestTaskCount(request: Readonly<Record<string, unknown>>): number {
  const selection = request.selection as { task_ids?: unknown } | undefined;
  return Array.isArray(selection?.task_ids) ? selection.task_ids.length : 0;
}

/** What a completion started: re-runs plus accepted regrades, never the plan's count. */
function launchedText(plan: CompletionPlan, regradeFailures: number): string {
  const reruns = plan.requests.reduce((sum, request) => sum + requestTaskCount(request), 0);
  const regrades = plan.regrades.length - regradeFailures;
  const parts = [
    reruns ? `${reruns} re-run${reruns === 1 ? "" : "s"}` : null,
    regrades ? `${regrades} regrade${regrades === 1 ? "" : "s"}` : null,
  ].filter((part) => part !== null);
  return parts.length
    ? `Launched ${parts.join(" and ")} for this round.`
    : "Nothing launched for this round.";
}

/** The plan's pre-filled cap as field text; blank means every task at once. */
function planCap(plan: CompletionPlan): string {
  const run = plan.requests[0]?.run as Record<string, unknown> | undefined;
  return typeof run?.max_concurrency === "number" ? String(run.max_concurrency) : "";
}

/** The plan's pre-filled spend limit per task as field text; blank states none. */
function planSpendLimit(plan: CompletionPlan): string {
  const run = plan.requests[0]?.run as Record<string, unknown> | undefined;
  return typeof run?.max_spend_per_run_usd === "number" ? String(run.max_spend_per_run_usd) : "";
}

/** Whether the plan's launch goes through the gateway, where a run's key has a budget. */
function planUsesGateway(plan: CompletionPlan): boolean {
  return (plan.requests[0]?.run as Record<string, unknown> | undefined)?.gateway === "litellm";
}

/** Whether a plan spends platform money: a gateway run naming no credential. */
function planOnPlatform(plan: CompletionPlan): boolean {
  const run = plan.requests[0]?.run as Record<string, unknown> | undefined;
  return run?.gateway === "litellm" && !run.credential_id;
}

/** Field text as the number a run field takes; blank is `null`. */
function fieldNumber(text: string): number | null {
  return text.trim() === "" ? null : Number(text);
}

/** A server-built request with the run fields the confirm changed. */
function withRunFields(
  request: Record<string, unknown>,
  changed: Record<string, number | null>,
): Record<string, unknown> {
  return { ...request, run: { ...(request.run as Record<string, unknown>), ...changed } };
}

/** Complete a round: its missing tasks, its model locked, and a judge that may
 *  change, since the judge is not part of the round's identity (2026-10-08). */
function CompleteRoundAction({
  datasetId,
  progress,
  incompleteRoundOffset,
}: {
  datasetId: string;
  progress: DatasetLeaderboardProgress;
  incompleteRoundOffset: number;
}) {
  const [state, setState] = useState<CompleteRoundState>({ step: "idle" });
  const [cap, setCap] = useState("");
  const [spend, setSpend] = useState("");
  const [choosingJudge, setChoosingJudge] = useState(false);
  const [judge, setJudge] = useState<CompletionJudge | null>(null);
  const [judgeRefusal, setJudgeRefusal] = useState<string | null>(null);
  const [replanning, setReplanning] = useState(false);
  const { identity } = useIdentity();
  const settingsSpendLimit = useSpendLimit(identity.userId).data?.maxSpendPerRunUsd;
  const configuration = progress.configuration;
  const fetchPlan = (chosen: CompletionJudge | null) =>
    fetchRoundCompletion(datasetId, configuration.digest, incompleteRoundOffset, chosen);
  // A refusal only the round's judge route causes keeps the confirm open, so the
  // caller can pick a judge they can run.
  const planned = (completion: RoundCompletion): CompleteRoundState => {
    if (completion.kind === "ready") return { step: "confirm", plan: completion };
    return completion.judgeReplaceable
      ? { step: "confirm", plan: null, refusal: completion.reason }
      : { step: "refused", message: completion.reason };
  };
  const prefill = (completion: RoundCompletion) => {
    if (completion.kind !== "ready") return;
    setCap(planCap(completion));
    setSpend(planSpendLimit(completion));
  };
  const prepare = async (chosen: CompletionJudge | null) => {
    setState({ step: "preparing" });
    try {
      const completion = await fetchPlan(chosen);
      prefill(completion);
      if (completion.kind === "refused" && completion.judgeReplaceable) setChoosingJudge(true);
      setState(planned(completion));
    } catch (error) {
      setState({ step: "failed", message: errorMessage(error) });
    }
  };
  // A judge change re-plans inside the open confirm: leaving it would unmount the
  // picker and drop the pick.
  const replan = async (chosen: CompletionJudge | null) => {
    setReplanning(true);
    try {
      const completion = await fetchPlan(chosen);
      if (state.step === "confirm" && state.plan === null) prefill(completion);
      setState(planned(completion));
    } catch (error) {
      setState({ step: "failed", message: errorMessage(error) });
    } finally {
      setReplanning(false);
    }
  };
  // Re-plan first: a contributor may have filled tasks while the confirm sat open.
  const launch = async (
    confirmed: CompletionPlan,
    limit: number | null,
    spendLimit: number | null,
  ) => {
    setState({ step: "launching" });
    const groupIds: string[] = [];
    try {
      const plan = await fetchPlan(judge);
      if (plan.kind !== "ready") {
        setState(planned(plan));
        return;
      }
      if (
        JSON.stringify(plan.requests) !== JSON.stringify(confirmed.requests) ||
        JSON.stringify(plan.regrades) !== JSON.stringify(confirmed.regrades)
      ) {
        setState({ step: "confirm", plan, changed: true });
        return;
      }
      // Unchanged fields post the server's body byte for byte.
      const changed: Record<string, number | null> = {};
      if (limit !== fieldNumber(planCap(plan))) changed.max_concurrency = limit;
      if (planUsesGateway(plan) && spendLimit !== fieldNumber(planSpendLimit(plan))) {
        changed.max_spend_per_run_usd = spendLimit;
      }
      for (const request of plan.requests) {
        const body = Object.keys(changed).length ? withRunFields(request, changed) : request;
        groupIds.push((await submitRunGroupBody(body)).groupId);
      }
      // A regrade the server refuses (no retained evidence) is named, not hidden.
      const regradeFailures: string[] = [];
      for (const regrade of plan.regrades) {
        try {
          // The plan regrades only a task whose round is on its latest version.
          await retryTrialGrading(regrade.trialId, {
            ...(judge ? { env: { ...judge.env }, judgeCredentialId: judge.credentialId ?? undefined } : {}),
          });
        } catch (error) {
          regradeFailures.push(`${taskName(progress, regrade.taskId)}: ${errorMessage(error)}`);
        }
      }
      setState({ step: "launched", plan, groupIds, regradeFailures });
    } catch (error) {
      const launched = groupIds.length
        ? ` (${groupIds.length} of ${confirmed.requests.length} groups launched)`
        : "";
      setState({ step: "failed", message: `${errorMessage(error)}${launched}` });
    }
  };
  if (state.step === "confirm") {
    const plan = state.plan;
    const tasks = taskCount(plan?.missingTaskCount ?? progress.missingTaskTotal);
    const limit = fieldNumber(cap);
    const gateway = plan !== null && planUsesGateway(plan);
    const spendRefusal = gateway ? spendLimitRefusal(spend) : null;
    const capRefusal =
      limit !== null && (!Number.isSafeInteger(limit) || limit < 1)
        ? "Enter a positive whole number, or leave it blank to run every task at once."
        : null;
    const regraded = new Set(plan?.regrades.map((regrade) => regrade.taskId));
    return (
      <section
        role="group"
        aria-label="Confirm round completion"
        className="mt-2 grid gap-3 rounded-[var(--radius)] border border-border p-3"
      >
        <p>
          {state.changed ? "The round changed since you opened this. " : ""}
          {`Launches the ${tasks} this round is missing with its model locked`}
          {` (${configuration.harness} ${configuration.harnessVersion}, ${configuration.reasoningEffort})`}
          {plan !== null && planOnPlatform(plan) ? " on platform funding." : " on your own credential."}
        </p>
        <dl aria-label="Round model (locked)" className="grid gap-1 text-faint">
          <dt className="font-mono text-[10.5px]">model · locked</dt>
          <dd>
            {configurationModelLabel(configuration.modelProvider, configuration.modelName)}
            {configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : ""}
            {frozenSuffix(configuration)}
            {` · ${configuration.harness} ${configuration.harnessVersion} · ${configuration.reasoningEffort}`}
            {configuration.credentialSource ? ` · ${configuration.credentialSource}` : ""}
          </dd>
        </dl>
        <ul aria-label="Tasks to complete" className="grid gap-1">
          {progress.missingTasks.map((task) => (
            <li key={task.taskId} className="flex items-center gap-2">
              {plan ? (
                <Chip tone={regraded.has(task.taskId) ? "accent" : "neutral"}>
                  {regraded.has(task.taskId) ? "regrade" : "re-run"}
                </Chip>
              ) : null}
              <Link className="underline" href={`/tasks/${task.taskId}`}>{task.name}</Link>
            </li>
          ))}
        </ul>
        <fieldset className="grid gap-2" aria-label="Completion judge">
          <label className="flex items-center gap-2">
            <input
              type="radio"
              name="completion-judge"
              checked={!choosingJudge}
              onChange={() => {
                setChoosingJudge(false);
                setJudge(null);
                setJudgeRefusal(null);
                void replan(null);
              }}
            />
            {`Keep the round's judge (${judgesText(configuration.judges)})`}
          </label>
          {state.refusal ? (
            <p role="alert" className="text-err">{`${state.refusal}, or choose another judge.`}</p>
          ) : null}
          <label className="flex items-center gap-2">
            <input
              type="radio"
              name="completion-judge"
              checked={choosingJudge}
              onChange={() => setChoosingJudge(true)}
            />
            Choose another judge
          </label>
          {choosingJudge ? (
            <CompletionJudgePicker
              devUserId={identity.userId}
              onChange={(chosen, refusal) => {
                setJudgeRefusal(refusal);
                if (refusal === null && chosen && JSON.stringify(chosen) !== JSON.stringify(judge)) {
                  setJudge(chosen);
                  void replan(chosen);
                }
              }}
            />
          ) : null}
        </fieldset>
        <div className="flex flex-wrap items-center gap-2">
          {plan?.requests.length ? (
            <label className="flex items-center gap-1">
              At most
              <input
                type="number"
                min={1}
                step={1}
                value={cap}
                placeholder="all"
                aria-label="Tasks at a time"
                className="input w-16"
                onChange={(event) => setCap(event.target.value)}
              />
              at a time
            </label>
          ) : null}
          {gateway ? (
            <label className="flex items-center gap-1">
              Spend at most $
              <input
                type="number"
                min={0}
                step={0.01}
                value={spend}
                placeholder={spendLimitPlaceholder(settingsSpendLimit)}
                aria-label="Max spend per task"
                className="input w-40"
                onChange={(event) => setSpend(event.target.value)}
              />
              per task
            </label>
          ) : null}
          <Button
            variant="primary"
            size="sm"
            disabled={
              plan === null ||
              replanning ||
              capRefusal !== null ||
              spendRefusal !== null ||
              (choosingJudge && (judge === null || judgeRefusal !== null))
            }
            onClick={() => plan && void launch(plan, limit, fieldNumber(spend))}
          >
            {`Launch ${tasks}`}
          </Button>
          <Button size="sm" onClick={() => setState({ step: "idle" })}>Cancel</Button>
        </div>
        {choosingJudge && judgeRefusal ? <p role="alert" className="text-err">{judgeRefusal}</p> : null}
        {capRefusal ? <p role="alert" className="text-err">{capRefusal}</p> : null}
        {spendRefusal ? <p role="alert" className="text-err">{spendRefusal}</p> : null}
      </section>
    );
  }
  if (state.step === "launched") {
    return (
      <div role="status" className="mt-2 grid gap-1">
        <div className="flex flex-wrap items-center gap-3 text-ok">
          <span>{launchedText(state.plan, state.regradeFailures.length)}</span>
          {state.groupIds.map((groupId) => (
            <Link key={groupId} className="underline" href={`/benchmarks/${datasetId}?view=runs&group=${groupId}`}>
              Open run group
            </Link>
          ))}
        </div>
        {state.regradeFailures.map((failure) => (
          <p key={failure} role="alert" className="text-err">{`Regrade refused for ${failure}`}</p>
        ))}
      </div>
    );
  }
  const busy = state.step === "preparing" || state.step === "launching";
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <Button variant="primary" disabled={busy} onClick={() => void prepare(judge)}>
        {state.step === "preparing"
          ? "Preparing…"
          : state.step === "launching"
            ? "Launching…"
            : `Complete this round (${taskCount(progress.missingTaskTotal)})`}
      </Button>
      {state.step === "refused" || state.step === "failed" ? (
        <p role="alert" className="text-err">{state.message}</p>
      ) : null}
    </div>
  );
}

/** A missing task's name from the progress page, or its id when off this page. */
function taskName(progress: DatasetLeaderboardProgress, taskId: string): string {
  return progress.missingTasks.find((task) => task.taskId === taskId)?.name ?? taskId;
}

/** The launcher's judge picker; mounted only while choosing, so the panel does
 *  not fetch the vault and judge catalog by default. */
function CompletionJudgePicker({
  devUserId,
  onChange,
}: {
  devUserId: string;
  onChange: (judge: CompletionJudge | null, refusal: string | null) => void;
}) {
  const judge = useJudgeSetup(devUserId);
  const env = judgeSelectionEnvironment(
    judge.judgeSources,
    judge.judgeBackend,
    judge.judgeModel,
    judge.judgeEffort,
  );
  const refusal =
    judge.judgeCatalogRefusal ??
    (judge.judgeBackend
      ? judgeConfigurationRefusal(
          judge.judgeSources,
          judge.judgeBackend,
          judge.judgeModel,
          judge.judgeEffort,
          judge.judgeCredentialId,
        )
      : "Pick a judge.");
  const chosen = env
    ? { env, credentialId: judge.judgeCredentialId || null }
    : null;
  const chosenKey = JSON.stringify(chosen);
  useEffect(() => {
    onChange(chosen, refusal);
    // The pick is reported by value; `onChange` is a fresh closure every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [chosenKey, refusal]);
  return (
    <div className="grid gap-2 sm:grid-cols-2">
      <JudgeControls
        judgeCredentialId={judge.judgeCredentialId}
        onPickJudgeCredential={judge.setJudgeCredentialId}
        judgeBackend={judge.judgeBackend}
        onPickJudgeBackend={judge.pickJudgeBackend}
        judgeModel={judge.judgeModel}
        onPickJudgeModel={judge.pickJudgeModel}
        judgeEffort={judge.judgeEffort}
        onPickJudgeEffort={judge.setJudgeEffort}
        judgeChoices={judge.judgeChoices}
        judgeSources={judge.judgeSources}
        judgeCatalogLoading={judge.judgeCatalogLoading}
        judgeCatalogError={judge.judgeCatalogError}
        onRetryJudgeCatalog={() => void judge.retryJudgeCatalog()}
        judgeCredentialsLoading={judge.judgeCredentialsLoading}
        judgeCredentialsError={judge.judgeCredentialsError}
        onRetryJudgeCredentials={() => void judge.retryJudgeCredentials()}
      />
    </div>
  );
}

/** A thrown value's message, for an inline alert. */
function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** The round's credential routes; the agent's only when every trial used the same one. */
function routesText(configuration: DatasetLeaderboardProgress["configuration"]): string {
  const judge = configuration.judges[0];
  const provider = judge?.credentialProvider ? ` (${judge.credentialProvider})` : "";
  return [
    configuration.credentialSource ? `Credential route: ${configuration.credentialSource}` : "",
    judge?.credentialSource ? `Judge route: ${judge.credentialSource}${provider}` : "",
  ].filter(Boolean).join(" · ");
}

/** One incomplete round: its setup, routes, missing tasks and the action to finish it. */
function IncompleteRoundProgress({
  datasetId,
  progress,
  incompleteRoundTotal,
  incompleteRoundOffset,
  onIncompleteOffsetChange,
  onMissingOffsetChange,
}: {
  datasetId: string;
  progress: DatasetLeaderboardProgress;
  incompleteRoundTotal: number;
  incompleteRoundOffset: number;
  onIncompleteOffsetChange: (offset: number) => void;
  onMissingOffsetChange: (offset: number) => void;
}) {
  const missingCount = progress.missingTaskTotal;
  const configuration = progress.configuration;
  const options = Object.entries(configuration.agentOptions)
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([name, value]) => `${name}=${JSON.stringify(value)}`)
    .join(", ") || "default";
  const routes = routesText(configuration);
  const missingShown = progress.missingTasks.length;
  const missingFirst = missingShown === 0 ? 0 : progress.missingTaskOffset + 1;
  const missingLast = progress.missingTaskOffset + missingShown;
  return (
    <section aria-label="Incomplete benchmark round">
      <h3 className="mb-2 text-faint">
        {incompleteRoundOffset === 0 ? "Closest incomplete round" : "Incomplete round"}
      </h3>
      <p>
        {progress.coveredTaskCount}/{progress.taskCount} tasks complete · {missingCount} remaining
        {progress.olderVersionTaskCount > 0 ? ` · ${progress.olderVersionTaskCount} counted from an older task version` : ""}
      </p>
      {progress.scoreSoFar != null ? <p className="mt-1 text-muted">Mean so far {progress.scoreSoFar.toFixed(4)}</p> : null}
      <CompleteRoundAction
        key={`${configuration.digest}:${incompleteRoundOffset}`}
        datasetId={datasetId}
        progress={progress}
        incompleteRoundOffset={incompleteRoundOffset}
      />
      <p className="mt-1 text-faint">{`Contributors: ${contributorsText(progress.contributors)}`}</p>
      <p className="mt-1 text-faint">
        {configurationModelLabel(configuration.modelProvider, configuration.modelName)}
        {configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : ""}
        {frozenSuffix(configuration)}
        {` · ${configuration.harness} ${configuration.harnessVersion}`}
        {` · ${configuration.reasoningEffort} · round #${progress.roundNumber}`}
      </p>
      {routes ? <p className="mt-1 text-faint">{routes}</p> : null}
      <p className="mt-1 text-faint">
        {`Judge: ${judgesText(configuration.judges)} · Options: ${options}`}
      </p>
      <details className="mt-2" open={missingCount <= 10}>
        <summary className="cursor-pointer text-accent">
          {missingCount} missing task{missingCount === 1 ? "" : "s"}
        </summary>
        <ul className="mt-2 space-y-1 pl-4">
          {progress.missingTasks.map((task) => (
            <li key={task.taskId}>
              <Link className="underline" href={`/tasks/${task.taskId}`}>
                {task.name}
              </Link>
              {` v${task.taskVersion}`}
            </li>
          ))}
        </ul>
        <nav aria-label="Missing task pages" className="mt-3 flex items-center gap-2 text-faint">
          <span>
            {missingShown === 0
              ? `0 of ${missingCount} missing tasks`
              : `${missingFirst}–${missingLast} of ${missingCount} missing tasks`}
          </span>
          <Button
            size="sm"
            disabled={progress.missingTaskOffset === 0}
            onClick={() => onMissingOffsetChange(Math.max(0, progress.missingTaskOffset - progress.missingTaskLimit))}
          >
            Previous missing tasks
          </Button>
          <Button
            size="sm"
            disabled={missingShown === 0 || missingLast >= missingCount}
            onClick={() => onMissingOffsetChange(progress.missingTaskOffset + progress.missingTaskLimit)}
          >
            Next missing tasks
          </Button>
        </nav>
      </details>
      <nav aria-label="Incomplete round pages" className="mt-3 flex items-center justify-end gap-2 text-faint">
        <span>
          {incompleteRoundOffset + 1} of {incompleteRoundTotal} incomplete rounds
        </span>
        <Button
          size="sm"
          disabled={incompleteRoundOffset === 0}
          onClick={() => onIncompleteOffsetChange(Math.max(0, incompleteRoundOffset - 1))}
        >
          Previous incomplete round
        </Button>
        <Button
          size="sm"
          disabled={incompleteRoundOffset + 1 >= incompleteRoundTotal}
          onClick={() => onIncompleteOffsetChange(incompleteRoundOffset + 1)}
        >
          Next incomplete round
        </Button>
      </nav>
    </section>
  );
}
