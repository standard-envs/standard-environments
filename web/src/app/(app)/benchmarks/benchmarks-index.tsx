"use client";

import Link from "next/link";
import { useState } from "react";

import { CustomBenchmarkCards } from "@/components/custom-benchmark-cards";
import { UnavailablePanel } from "@/components/unavailable-panel";
import { Button } from "@/components/ui/button";
import { Chip } from "@/components/ui/chip";
import { WorkspaceHeader } from "@/components/workspace-header";
import {
  DERIVED_CORPUS_ID,
  type DatasetLeaderboardContributor,
  type DatasetLeaderboardProgress,
  knownLicense,
  type DatasetSummary,
  fetchRoundCompletion,
} from "@/data/dataset-client";
import { submitRunGroupBody } from "@/data/run-groups-client";
import {
  useDatasetFacets,
  useDatasetLeaderboard,
  useDatasets,
} from "@/data/hooks";
import { useCustomBenchmarks } from "@/data/custom-benchmarks-hooks";
import { useSpendLimit } from "@/data/spend-limit-hooks";
import { useIdentity } from "@/lib/identity";
import { spendLimitPlaceholder, spendLimitRefusal } from "@/lib/spend-limit";
import { formatViewerDate } from "@/lib/utils";

import { BenchmarkFilters, useBenchmarkFilters } from "./benchmark-filters";
import { frozenValuesLabel } from "./completed-runs-table";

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
  /* The caller's private benchmarks sit apart: never filtered, faceted or counted. */
  const mine = useCustomBenchmarks(identity.userId);
  const filtered = Boolean(filters.q || filters.domain?.length || filters.capability?.length || filters.category);
  const rows = benchmarks.data?.items;
  const derived = rows?.some((row) => row.derived) ?? false;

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
        <p className="max-w-2xl text-[13px] leading-relaxed text-muted">
          Every published benchmark. Open one to see its domain and capability breakdown and
          every task in it; open a task to see what it is comprised of and
          every run recorded against it.
        </p>

        {mine.error ? (
          <p role="alert" className="mt-4 text-xs text-err">
            Could not load your private benchmarks.{" "}
            <button type="button" className="underline" onClick={() => void mine.refetch()}>
              Retry
            </button>
          </p>
        ) : null}
        {mine.data && mine.data.length > 0 ? (
          <section aria-label="Mine" className="surface-card mt-4 overflow-hidden">
            <div className="flex items-center gap-2 border-b border-border-soft bg-elev/65 px-4 py-2.5">
              <span className="section-label">Mine</span>
              <span className="font-mono text-[10.5px] text-faint">
                private · only you can see these
              </span>
            </div>
            <CustomBenchmarkCards benchmarks={mine.data} />
          </section>
        ) : null}

        <BenchmarkFilters filters={filters} update={update} facets={facets.data} facetsLoading={facets.isPending} />
        {facets.error ? <p role="alert" className="mt-3 text-xs text-err">Domain and capability options could not be loaded. <button type="button" className="underline" onClick={() => void facets.refetch()}>Retry</button></p> : null}

        {benchmarks.error ? (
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
              <BenchmarkCard key={benchmark.id} benchmark={benchmark} />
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
 * The live wire already qualifies `name` with its own org prefix — e.g.
 * `org: "gair"`, `name: "gair/agencybench"` — so the pretty name is derived
 * from the basename after the last `/`, never the whole qualified string
 * (which would title-case to something like "Gair/agencybench").
 *
 * "apex-agents/apex-agents" -> "Apex Agents". AgencyBench also keeps its
 * product spelling when an older publication identifies its edition as `lite`.
 */
function prettyBenchmarkName(benchmark: DatasetSummary): string {
  const { name } = benchmark;
  const basename = name.includes("/") ? name.slice(name.lastIndexOf("/") + 1) : name;
  if (
    benchmark.org.toLowerCase() === "gair" &&
    ["agencybench", "lite"].includes(basename.toLowerCase())
  ) {
    return "AgencyBench";
  }
  const displaySlug =
    basename.toLowerCase() === "lite" && name.includes("/")
      ? `${benchmark.org}-${basename}`
      : basename;
  const words = displaySlug.split(/[-_]+/).filter(Boolean);
  if (words.length === 0) return basename;
  return words
    .map((word) =>
      word.toLowerCase() === "aa"
        ? "AA"
        : word[0]!.toUpperCase() + word.slice(1),
    )
    .join(" ");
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

function BenchmarkCard({ benchmark }: { benchmark: DatasetSummary }) {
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

function BenchmarkLeaderboard({ datasetId }: { datasetId: string }) {
  return (
    <div className="border-t border-border-soft px-5 py-4 font-mono text-[11px]">
      <p className="mb-3 text-faint">
        Each completed round uses one score per task and ranks by its mean score.
      </p>
      <CompleteSnapshotLeaderboard datasetId={datasetId} />
    </div>
  );
}

function CompleteSnapshotLeaderboard({ datasetId }: { datasetId: string }) {
  const { identity } = useIdentity();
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
  if (page) {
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
  if (leaderboard.error) {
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
      {shown > 0 ? (
        <div>
          {shown < page.total ? (
            <p className="mb-2 text-faint">
              Showing the top {shown.toLocaleString()} of {page.total.toLocaleString()} completed rounds inline.
            </p>
          ) : null}
          <div className="overflow-x-auto">
          <table aria-label="Benchmark leaderboard" className="w-full text-left">
            <thead className="text-faint">
              <tr>
                {["Mean score", "Model", "Harness", "Reasoning", "Judge", "Options", "Round", "Contributors", "Attempts", "Evidence", "Cost", "Runtime", "Completed", "Analysis"].map((heading) => (
                  <th key={heading} className="px-2 py-1 font-normal">{heading}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {page.items.map((row, index) => {
                const costCoverage = `${row.costCoveredTasks}/${row.taskCount}`;
                const runtimeCoverage = `${row.runtimeCoveredTasks}/${row.taskCount}`;
                const extraAttempts = row.attemptCount - row.taskCount;
                const options = Object.entries(row.configuration.agentOptions)
                  .sort(([left], [right]) => left.localeCompare(right))
                  .map(([name, value]) => `${name}=${JSON.stringify(value)}`)
                  .join(", ") || "default";
                return (
                  <tr key={row.roundId ?? `${row.configuration.digest}-${row.roundNumber}-${index}`} className="border-t border-border-soft" title={row.configuration.digest}>
                    <td className="px-2 py-2 text-ok">{row.score.toFixed(3)}</td>
                    <td className="px-2 py-2">
                      {row.configuration.modelProvider}/{row.configuration.modelName}
                      {row.configuration.modelQuantization ? ` · ${row.configuration.modelQuantization}` : ""}
                      {frozenSuffix(row.configuration)}
                    </td>
                    <td className="px-2 py-2">{row.configuration.harness} {row.configuration.harnessVersion}</td>
                    <td className="px-2 py-2">{row.configuration.reasoningEffort}</td>
                    <td className="px-2 py-2">
                      {row.configuration.judge.backend}/{row.configuration.judge.model}
                      {row.configuration.judge.modelQuantization ? ` · ${row.configuration.judge.modelQuantization}` : ""}
                      {` · ${row.configuration.judge.effort}`}
                    </td>
                    <td className="px-2 py-2">{options}</td>
                    <td className="px-2 py-2" title="Recomputed from currently eligible trials">#{row.roundNumber}</td>
                    <td className="px-2 py-2">{contributorsText(row.contributors)}</td>
                    <td className="px-2 py-2">{extraAttempts > 0 ? `${row.attemptCount} (${extraAttempts} extra attempts)` : row.attemptCount}</td>
                    <td className="px-2 py-2">{row.importedTaskCount === 0 ? "attested" : `${row.importedTaskCount}/${row.taskCount} imported`}</td>
                    <td className="px-2 py-2" title={`${costCoverage} tasks reported cost`}>
                      {row.costUsd === null ? "—" : `$${row.costUsd.toFixed(2)}`} · {costCoverage}
                    </td>
                    <td className="px-2 py-2" title={`${runtimeCoverage} tasks reported runtime`}>
                      {row.runtimeSeconds === null ? "—" : `${Math.round(row.runtimeSeconds)}s`} · {runtimeCoverage}
                    </td>
                    <td className="whitespace-nowrap px-2 py-2">{formatViewerDate(row.completedAt)}</td>
                    <td className="whitespace-nowrap px-2 py-2">
                      {row.latestAnalysisId ? (
                        <Link className="text-accent underline-offset-2 hover:underline" href={`/benchmarks/analyses/${row.latestAnalysisId}`}>
                          View analysis
                        </Link>
                      ) : "—"}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          </div>
        </div>
      ) : (
        <p className="py-2 text-faint">No completed benchmark rounds yet.</p>
      )}
      </section>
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

/** A round's frozen model values after its name, e.g. " · temperature 0.6 · cache_type_kv q8_0";
    they are what tells two rounds on one model apart. */
function frozenSuffix(configuration: {
  readonly modelParameters?: Readonly<Record<string, number>> | null;
  readonly modelLoadSettings?: Readonly<Record<string, string | readonly string[]>> | null;
}): string {
  return [
    ...frozenValuesLabel(configuration.modelParameters ?? {}),
    ...frozenValuesLabel(configuration.modelLoadSettings ?? {}),
  ]
    .map((label) => ` · ${label}`)
    .join("");
}

/** Each contributor with their task count, largest share first, as the API orders them. */
function contributorsText(contributors: readonly DatasetLeaderboardContributor[]): string {
  return contributors.map((share) => `${share.name} · ${share.taskCount}`).join(", ") || "—";
}

type CompletionPlan = {
  readonly missingTaskCount: number;
  readonly requests: readonly Record<string, unknown>[];
};

type CompleteRoundState =
  | { readonly step: "idle" | "preparing" | "launching" }
  | { readonly step: "confirm"; readonly plan: CompletionPlan; readonly changed?: boolean }
  | { readonly step: "launched"; readonly plan: CompletionPlan; readonly groupIds: readonly string[] }
  | { readonly step: "refused" | "failed"; readonly message: string };

/** "N task(s)" for a confirm or success line. */
function taskCount(count: number): string {
  return `${count} task${count === 1 ? "" : "s"}`;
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

/** Fetch the server-built launch for this round, confirm it, then post it with the chosen cap. */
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
  const { identity } = useIdentity();
  const settingsSpendLimit = useSpendLimit(identity.userId).data?.maxSpendPerRunUsd;
  const configuration = progress.configuration;
  const fetchPlan = async (): Promise<CompletionPlan | string> => {
    const completion = await fetchRoundCompletion(
      datasetId,
      configuration.digest,
      incompleteRoundOffset,
    );
    return completion.kind === "ready" ? completion : completion.reason;
  };
  const prepare = async () => {
    setState({ step: "preparing" });
    try {
      const plan = await fetchPlan();
      if (typeof plan !== "string") {
        setCap(planCap(plan));
        setSpend(planSpendLimit(plan));
      }
      setState(typeof plan === "string" ? { step: "refused", message: plan } : { step: "confirm", plan });
    } catch (error) {
      setState({ step: "failed", message: errorMessage(error) });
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
      const plan = await fetchPlan();
      if (typeof plan === "string") {
        setState({ step: "refused", message: plan });
        return;
      }
      if (JSON.stringify(plan.requests) !== JSON.stringify(confirmed.requests)) {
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
      setState({ step: "launched", plan, groupIds });
    } catch (error) {
      const launched = groupIds.length
        ? ` (${groupIds.length} of ${confirmed.requests.length} groups launched)`
        : "";
      setState({ step: "failed", message: `${errorMessage(error)}${launched}` });
    }
  };
  if (state.step === "confirm") {
    const tasks = taskCount(state.plan.missingTaskCount);
    const limit = fieldNumber(cap);
    const gateway = planUsesGateway(state.plan);
    const spendRefusal = gateway ? spendLimitRefusal(spend) : null;
    const capRefusal =
      limit !== null && (!Number.isSafeInteger(limit) || limit < 1)
        ? "Enter a positive whole number, or leave it blank to run every task at once."
        : null;
    return (
      <div role="group" aria-label="Confirm round completion" className="mt-2 flex flex-wrap items-center gap-2">
        <span>
          {state.changed ? "The round changed since you opened this. " : ""}
          {`Launches the ${tasks} this round is missing with its exact configuration`}
          {` (${configuration.harness} ${configuration.harnessVersion}, ${configuration.reasoningEffort})`}
          {" on your own credential."}
        </span>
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
          disabled={capRefusal !== null || spendRefusal !== null}
          onClick={() => void launch(state.plan, limit, fieldNumber(spend))}
        >
          {`Launch ${tasks}`}
        </Button>
        <Button size="sm" onClick={() => setState({ step: "idle" })}>Cancel</Button>
        {capRefusal ? <p role="alert" className="text-err">{capRefusal}</p> : null}
        {spendRefusal ? <p role="alert" className="text-err">{spendRefusal}</p> : null}
      </div>
    );
  }
  if (state.step === "launched") {
    return (
      <div role="status" className="mt-2 flex flex-wrap items-center gap-3 text-ok">
        <span>{`Launched ${taskCount(state.plan.missingTaskCount)} for this round.`}</span>
        {state.groupIds.map((groupId) => (
          <Link key={groupId} className="underline" href={`/benchmarks/${datasetId}?view=runs&group=${groupId}`}>
            Open run group
          </Link>
        ))}
      </div>
    );
  }
  const busy = state.step === "preparing" || state.step === "launching";
  return (
    <div className="mt-2 flex flex-wrap items-center gap-2">
      <Button variant="primary" disabled={busy} onClick={() => void prepare()}>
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

/** A thrown value's message, for an inline alert. */
function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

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
      </p>
      <CompleteRoundAction
        key={`${configuration.digest}:${incompleteRoundOffset}`}
        datasetId={datasetId}
        progress={progress}
        incompleteRoundOffset={incompleteRoundOffset}
      />
      <p className="mt-1 text-faint">{`Contributors: ${contributorsText(progress.contributors)}`}</p>
      <p className="mt-1 text-faint">
        {configuration.modelProvider}/{configuration.modelName}
        {configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : ""}
        {frozenSuffix(configuration)}
        {` · ${configuration.harness} ${configuration.harnessVersion}`}
        {` · ${configuration.reasoningEffort} · round #${progress.roundNumber}`}
      </p>
      {configuration.credentialSource ? (
        <p className="mt-1 text-faint">
          {`Credential route: ${configuration.credentialSource}`}
          {configuration.judge.credentialSource
            ? ` · Judge route: ${configuration.judge.credentialSource}`
            : ""}
          {configuration.judge.credentialProvider
            ? ` (${configuration.judge.credentialProvider})`
            : ""}
        </p>
      ) : null}
      <p className="mt-1 text-faint">
        {`Judge: ${configuration.judge.backend}/${configuration.judge.model}`}
        {configuration.judge.modelQuantization ? ` · ${configuration.judge.modelQuantization}` : ""}
        {` · ${configuration.judge.effort} · Options: ${options}`}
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
