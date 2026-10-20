"use client";

import { Fragment, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { frozenValuesLabel } from "@/lib/leaderboard-format";
import { configurationModelLabel } from "@/lib/self-hosted";
import { retainedCostLabel, retainedRunTokenCounts, type RetainedMetrics } from "@/lib/retained-metrics";
import Link from "next/link";

import {
  displayRunModels,
  type EvaluationConfiguration,
  type Run,
  type SelfHostedReasoning,
} from "@/data/runs-client";
import { formatDuration, formatViewerTimestamp } from "@/lib/utils";
import { skillOverlayName } from "@/data/run-skill-overlay";
import { RunDeleteMenu } from "@/components/run-delete";
import { useRunTrialSummaries } from "@/data/runs-hooks";
import { useIdentity } from "@/lib/identity";
import { Button } from "@/components/ui/button";

/** The registry's name for the reasoning a self-hosted run froze. */
const REASONING = "reasoning";
const PASS_RATE_COLUMNS = 10;

function targetLabel(
  configurations: readonly EvaluationConfiguration[],
  key: (configuration: EvaluationConfiguration) => string,
  value: (configuration: EvaluationConfiguration) => string,
  submitted: string | null,
): string | null {
  const resolvedTargets = new Set(configurations.map(key));
  const labels = [...new Set(configurations.map(value))];
  for (const target of submitted?.split(" + ") ?? []) {
    const routedTarget = target.includes("/") ? target.slice(target.indexOf("/") + 1) : target;
    const alreadyResolved = resolvedTargets.has(target) || resolvedTargets.has(routedTarget);
    if (target && !alreadyResolved && !labels.includes(target)) {
      labels.push(target);
    }
  }
  return labels.length > 0 ? labels.join(" + ") : null;
}

/** A self-hosted model's own server decides its effort; say what it stated. */
function modelDefaultLabel(reasoning: SelfHostedReasoning): string {
  if (reasoning.defaultEffort) return `model default: ${reasoning.defaultEffort}`;
  return reasoning.supports ? "model default (reasoning)" : "model default";
}

/** A run's effort; one not recorded yet shows the reasoning its route froze. */
function effortLabel(value: string, run: Run): string {
  if (value !== "provider_default") return value;
  const frozen = run.modelSampling?.[REASONING];
  if (typeof frozen === "string") return frozen;
  return run.modelReasoning ? modelDefaultLabel(run.modelReasoning) : "Not recorded";
}

/** Old self-hosted aliases end in a digest; the frozen quant names the build. */
function withQuant(model: string | null, quant: string | undefined): string | null {
  if (!model || !quant) return model;
  const slug = quant.toLowerCase().replace(/[^a-z0-9.-]+/g, "-");
  return model.endsWith(`-${slug}`) ? model : `${model} · ${quant}`;
}

export function runModelLabel(run: Run): string {
  return targetLabel(
    run.evaluationConfigurations ?? [],
    (configuration) => configurationModelLabel(configuration.modelProvider, configuration.modelName),
    (configuration) =>
      `${configurationModelLabel(configuration.modelProvider, configuration.modelName)}${configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : ""}`,
    withQuant(displayRunModels(run.model), run.modelQuantization),
  ) ?? "—";
}

/** What a self-hosted run froze, e.g. "context_length 128000 · temperature 0.6": its
    recorded parameters, else the route's sampling, then load settings and lanes. */
export function runSamplingLabel(run: Run): string | null {
  const recorded = (run.evaluationConfigurations ?? []).find(
    (configuration) => configuration.modelParameters,
  )?.modelParameters;
  // Reasoning is the run's effort and is shown there, not as a parameter.
  const sampling = Object.fromEntries(
    Object.entries(recorded ?? run.modelSampling ?? {}).filter(
      ([name]) => name !== REASONING,
    ),
  );
  const labels = [
    ...frozenValuesLabel(sampling),
    ...frozenValuesLabel(run.modelLoadSettings ?? {}),
    ...(run.modelParallelSlots ? [`lanes ${run.modelParallelSlots}`] : []),
  ];
  return labels.length > 0 ? labels.join(" · ") : null;
}

/** The model and quant; the frozen settings open from its arrow so the row stays one line. */
function ModelCell({ model, settings, shown, onToggle }: {
  model: string; settings: string | null; shown: boolean; onToggle: () => void;
}) {
  if (!settings) return <>{model}</>;
  return <>
    <button type="button" className="inline-flex items-start gap-1 text-left" aria-expanded={shown} onClick={onToggle}>
      {shown ? <ChevronDown size={12} className="mt-1 shrink-0" aria-hidden /> : <ChevronRight size={12} className="mt-1 shrink-0" aria-hidden />}{model}
    </button>
    {shown ? <div>{settings}</div> : null}
  </>;
}

export function runHarnessLabel(run: Run): string {
  return targetLabel(
    run.evaluationConfigurations ?? [],
    (configuration) => configuration.harness,
    (configuration) => `${configuration.harness} ${configuration.harnessVersion}`,
    run.agent,
  ) ?? "—";
}

/** Prefer retained efforts; use evaluated configuration when no effort was recorded. */
export function runReasoningLabel(run: Run): string {
  const retained = run.reasoningEfforts ?? [];
  const efforts = retained.length > 0 ? retained : (run.evaluationConfigurations ?? []).map((configuration) => configuration.reasoningEffort);
  return [...new Set(efforts.map((value) => effortLabel(value, run)))].join(" + ") || "—";
}

/** "continuation", or which harnesses asked for it and could not (single-turn). */
export function runContinuationLabel(run: Run): string | null {
  if (!run.continuation) return null;
  const { applied, unsupported } = run.continuation;
  const parts = [
    ...(applied.length > 0 ? ["continuation"] : []),
    ...(unsupported.length > 0
      ? [`continuation unsupported: ${unsupported.join(", ")}`]
      : []),
  ];
  return parts.join(" · ");
}

/** "prompts: <overlay>" when the run injected uploaded skills, else null. */
export function runSkillOverlayLabel(run: Run): string | null {
  return run.skillOverlay ? `prompts: ${skillOverlayName(run.skillOverlay)}` : null;
}

/** Missing or reversed timestamps have no trustworthy elapsed duration. */
function elapsedLabel(start: string | null, finish: string | null): string | null {
  if (!start || !finish) return null;
  const ms = Date.parse(finish) - Date.parse(start);
  if (!Number.isFinite(ms) || ms < 0) return null;
  return formatDuration(ms);
}

/** Each subtotal keeps its own coverage; cache and reasoning are not added again. */
function RunTokens({ metrics, counters = [] }: { metrics?: RetainedMetrics | null; counters?: readonly Pick<Run, "retainedMetrics" | "inputTokens" | "cachedTokens" | "outputTokens">[] }) {
  const counts = retainedRunTokenCounts(metrics, counters);
  if (!metrics && counts.every(({ value }) => value === null)) return <span aria-label="Token usage not recorded">—</span>;
  const input = counts[0], output = counts[1];
  const total = input.value !== null && output.value !== null ? input.value + output.value : null;
  const partial = input.partial || output.partial;
  return (
    <details className="group min-w-32 max-w-56" title="Total is input plus output. Cached input is included in input; reasoning tokens are included in output.">
      <summary className="inline-flex cursor-pointer list-none items-start gap-1 [&::-webkit-details-marker]:hidden">
        <ChevronRight size={12} className="mt-1 shrink-0 group-open:hidden" aria-hidden />
        <ChevronDown size={12} className="mt-1 hidden shrink-0 group-open:block" aria-hidden />
        {total === null ? "Total not recorded" : `${total.toLocaleString("en-US")} total${partial ? " · partial" : ""}`}
      </summary>
      {counts.map(({ label, text }) => <div key={label} className="text-muted">{label}: {text}</div>)}
    </details>
  );
}

/** Unique graded trials ordered by score, with stable ties independent of page order. */
function gradedTrials(members: readonly Run[]) {
  const trials = new Map<string, { id: string; owner: Run; reward: number }>();
  for (const owner of members) {
    for (const id of owner.trialIds) {
      const reward = owner.trialRewards?.[id];
      if (typeof reward === "number" && Number.isFinite(reward) && !trials.has(id)) trials.set(id, { id, owner, reward });
    }
  }
  return [...trials.values()].sort((a, b) => b.reward - a.reward || a.id.localeCompare(b.id));
}

// Review: loaded histories pool trials across jobs, which have no retained JobStats projection.
/** Estimate at least one full-mark success without constructing large combinations. */
function passRates(rewards: readonly number[]): number[] {
  const n = rewards.length, failures = rewards.filter((reward) => reward < 1).length;
  let miss = 1;
  return rewards.map((_, index) => {
    miss *= index < failures ? (failures - index) / (n - index) : 0;
    return 1 - miss;
  });
}

/** Combine only proven matching configurations of the same task version. */
function completedRunGroups(runs: readonly Run[], enabled: boolean): [string, Run[]][] {
  const groups = new Map<string, Run[]>();
  for (const run of runs) {
    const configs = run.evaluationConfigurations ?? [];
    // Eligible singletons keep this identity as siblings load. The configuration
    // digest includes skill content; owner-only overlay metadata cannot define grouping.
    const key = enabled && run.taskId && run.taskVersion !== null && configs.length === 1 && !run.evaluationConfigurationUnresolvedCount
      ? JSON.stringify([run.taskId, run.taskVersion, configs[0].digest, run.continuation, run.modelSampling])
      : run.jobId;
    const group = groups.get(key) ?? [];
    group.push(run);
    groups.set(key, group);
  }
  return [...groups.entries()];
}

/** Completed runs as a table; with `showVersion`, a Version column names each run's version. */
export function CompletedRunsTable({
  runs,
  ariaLabel,
  showTask = false,
  showVersion = false,
  scrollContained = false,
  groupRounds = false,
  moreRoundsAvailable = false,
  onShowAllRounds,
  active = true,
}: {
  runs: readonly Run[];
  ariaLabel: string;
  showTask?: boolean;
  /** Set for one task's runs across its versions: each row names the version it ran. */
  showVersion?: boolean;
  /** The caller supplies scrolling; keep headers visible inside that viewport. */
  scrollContained?: boolean;
  groupRounds?: boolean;
  moreRoundsAvailable?: boolean;
  onShowAllRounds?: () => void;
  active?: boolean;
}) {
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [settingsShown, setSettingsShown] = useState<Set<string>>(() => new Set());
  const [passRateStart, setPassRateStart] = useState(0);
  const { identity } = useIdentity();
  const groups = completedRunGroups(runs, groupRounds);
  const gradedByGroup = new Map(groups.map(([key, members]) => [key, gradedTrials(members)]));
  const bestTrialIds = groups.flatMap(([key, members]) => {
    const best = gradedByGroup.get(key)?.[0];
    const needsSummary = best && members.some((member) =>
      member.trialSummariesDeferred && member.trialIds.includes(best.id) && !member.trialSummaries?.[best.id]);
    return best && needsSummary ? [best.id] : [];
  });
  const expandedTrialIds = groups.flatMap(([key, members]) => expanded.has(key)
    ? members.filter((member) => member.trialSummariesDeferred).flatMap((member) => member.trialIds.filter((id) => !member.trialSummaries?.[id]))
    : []);
  const requestedTrialIds = [...new Set([...bestTrialIds, ...expandedTrialIds])];
  const details = useRunTrialSummaries(identity.userId, active ? requestedTrialIds : []);
  const maxK = Math.max(0, ...[...gradedByGroup.values()].map((trials) => trials.length));
  const rateStart = Math.min(passRateStart, Math.max(0, Math.floor((maxK - 1) / PASS_RATE_COLUMNS) * PASS_RATE_COLUMNS));
  const ks = Array.from({ length: Math.min(PASS_RATE_COLUMNS, maxK - rateStart) }, (_, index) => rateStart + index + 1);
  const headings = [
    "Date ran",
    ...(showTask ? ["Task"] : []),
    ...(showVersion ? ["Version"] : []),
    "Run elapsed",
    "Model",
    "Harness",
    "Reasoning",
    "Best grade",
    ...ks.map((k) => `pass@${k}`),
    "Trials",
    "Tokens",
    "Cost",
    "Details",
  ];
  return (
    <div className={scrollContained ? undefined : "overflow-x-auto"}>
      {details.error ? <div role="alert" className="text-err">
        Trial details could not be loaded. <Button size="sm" onClick={() => void details.retry()}>Retry trial details</Button>
      </div> : null}
      {maxK > PASS_RATE_COLUMNS ? <div role="group" aria-label={`${ariaLabel} pass rates`} className="flex items-center gap-3 py-2">
        <Button size="sm" disabled={rateStart === 0} onClick={() => setPassRateStart(rateStart - PASS_RATE_COLUMNS)}>Previous pass rates</Button>
        <span role="status">pass@{rateStart + 1}–pass@{rateStart + ks.length} of {maxK}</span>
        <Button size="sm" disabled={rateStart + ks.length >= maxK} onClick={() => setPassRateStart(rateStart + PASS_RATE_COLUMNS)}>Next pass rates</Button>
      </div> : null}
      <table aria-label={ariaLabel} className="w-full text-left">
        <thead className={scrollContained ? "sticky top-0 z-10 bg-panel" : undefined}>
          <tr className="border-b border-border-soft text-faint">
            {headings.map((heading) => (
              <th key={heading} scope="col" className="px-3 py-2 font-normal">
                {heading}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {groups.map(([groupKey, members]) => {
            const grouped = members.length > 1;
            const trials = new Map<string, Run>();
            for (const member of members) {
              for (const id of member.trialIds) if (!trials.has(id)) trials.set(id, member);
            }
            const trialIds = [...trials.keys()];
            const firstTrialByJob = new Map<string, string>();
            for (const [trialId, owner] of trials) {
              if (!firstTrialByJob.has(owner.jobId)) firstTrialByJob.set(owner.jobId, trialId);
            }
            const first = members[0];
            const partialHistory = groupRounds && groupKey !== first.jobId && moreRoundsAvailable;
            const graded = gradedByGroup.get(groupKey) ?? [];
            const best = graded[0];
            const rates = passRates(graded.map((trial) => trial.reward));
            const evidence = best ? best.owner.trialSummaries?.[best.id] ?? details.summaries[best.id] : null;
            const bestLoading = best && best.owner.trialSummariesDeferred && !evidence && !(best.id in details.summaries);
            const bestUsage = {
              retainedMetrics: evidence?.retained_metrics ?? null, costUsd: evidence?.cost_usd ?? null,
              inputTokens: evidence?.n_input_tokens, cachedTokens: evidence?.n_cache_tokens, outputTokens: evidence?.n_output_tokens,
            };
            const run = grouped ? { ...first, skillOverlay: undefined, modelLoadSettings: undefined, modelParallelSlots: undefined, trialIds,
              trialRewards: Object.assign({}, ...members.map((member) => member.trialRewards)),
              reward: best?.reward ?? null } : { ...first, reward: best?.reward ?? first.reward };
            const expandable = trialIds.length > 1 || expanded.has(groupKey) || partialHistory;
            // Review: keep the trial projection beside the single shared column renderer.
            // A one-use wrapper would add indirection without changing the tested column contract.
            const rows = [{ run, trialId: null as string | null, detailsState: "available" }, ...(expanded.has(groupKey) ? trialIds.map((trialId) => {
              const owner = trials.get(trialId)!;
              const evidence = owner.trialSummaries?.[trialId] ?? details.summaries[trialId];
              const loaded = !owner.trialSummariesDeferred || trialId in details.summaries;
              return { trialId, detailsState: evidence ? "available" : loaded ? "unavailable" : "loading", run: {
                ...owner, reward: evidence ? owner.trialRewards?.[trialId] ?? null : null,
                startedAt: evidence?.started_at ?? null, finishedAt: evidence?.finished_at ?? null,
                model: evidence?.model ?? null, agent: evidence ? `${evidence.agent}${evidence.agent_version ? ` ${evidence.agent_version}` : ""}` : null,
                reasoningEfforts: evidence?.reasoning_efforts ?? [],
                costUsd: evidence?.cost_usd ?? null, retainedMetrics: evidence?.retained_metrics ?? null,
                inputTokens: evidence?.n_input_tokens, cachedTokens: evidence?.n_cache_tokens, outputTokens: evidence?.n_output_tokens,
              } };
            }) : [])];
            return <Fragment key={groupKey}>{rows.map(({ run: row, trialId, detailsState }, index) => {
              const child = trialId !== null;
              // Review: missing best-trial evidence stays unknown; job totals cannot attribute usage to a trial.
              const usage = !child && trialIds.length > 0 ? bestUsage : row;
              const costTitle = [retainedCostLabel(usage.costUsd, usage.retainedMetrics), usage.retainedMetrics?.pricing_basis].filter(Boolean).join(" — ");
              const date = child ? row.startedAt : row.startedAt ?? row.submittedAt;
              const runtime = elapsedLabel(row.startedAt, row.finishedAt);
              const queued = child ? null : elapsedLabel(row.submittedAt, row.startedAt);
              return <tr key={trialId ?? "summary"} data-trial-row={child ? trialId : undefined}
                className={`border-b border-border-soft align-top${child ? " bg-elev" : ""}`}>
                <td className={`whitespace-nowrap py-2 pr-3 ${child ? "border-l-2 border-border pl-6" : "px-3"}`}>
                  {child ? <div className="text-faint">Trial {index}</div> : null}
                  {date ? <time dateTime={date} suppressHydrationWarning>{formatViewerTimestamp(date)}</time> : "—"}
                </td>
                {showTask ? (
                  <td className="px-3 py-2">
                    {row.taskId ? (
                      <Link
                        href={`/tasks/${row.taskId}/inspect`}
                        className="whitespace-nowrap underline"
                      >
                        {row.org ? `${row.org}/` : ""}{row.taskName ?? row.taskId}
                      </Link>
                    ) : row.taskName ?? "—"}
                  </td>
                ) : null}
                {showVersion ? (
                  <td className="whitespace-nowrap px-3 py-2">
                    {row.taskVersion === null ? "—" : `v${row.taskVersion}`}
                  </td>
                ) : null}
                <td className="whitespace-nowrap px-3 py-2">
                  <span title={grouped && !child ? undefined : child ? "Trial start to completion." : "Run start to completion, including setup, waits, and grading."} aria-label={(!grouped || child) && runtime === null ? "Run elapsed not recorded" : undefined}>{grouped && !child ? `${trialIds.length} ${partialHistory ? "loaded rounds" : "rounds"}` : runtime ?? "—"}</span>
                  {(!grouped || child) && queued !== null ? <div className="text-muted" title="Submission to run start; separate from run elapsed time.">Queued: {queued}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">
                  {child ? row.model ?? "—" : <ModelCell model={runModelLabel(row)} settings={runSamplingLabel(row)}
                    shown={settingsShown.has(groupKey)} onToggle={() => setSettingsShown((current) => {
                      const next = new Set(current);
                      if (next.has(groupKey)) next.delete(groupKey); else next.add(groupKey);
                      return next;
                    })} />}
                </td>
                <td className="px-3 py-2 text-muted">
                  {child ? row.agent ?? "—" : runHarnessLabel(row)}
                  {runContinuationLabel(row) ? <div>{runContinuationLabel(row)}</div> : null}
                  {runSkillOverlayLabel(row) ? <div>{runSkillOverlayLabel(row)}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">{child ? row.reasoningEfforts?.map((effort) => effortLabel(effort, row)).join(" + ") || "—" : runReasoningLabel(row)}</td>
                <td className="px-3 py-2 text-ok">{row.reward?.toFixed(2) ?? "—"}{!child && partialHistory ? " · partial history" : ""}</td>
                {child
                  ? ks.length > 0 ? <td className="px-3 py-2" colSpan={ks.length}>—</td> : null
                  : ks.map((k) => <td key={k} className="px-3 py-2" title={partialHistory ? "Partial history: loaded graded trials only." : "Full-mark success (grade ≥ 1)."}>
                    {rates[k - 1] !== undefined ? `${(rates[k - 1] * 100).toFixed(2)}%` : "—"}
                  </td>)}
                <td className="px-3 py-2">{child ? 1 : expandable ? <button type="button"
                    className="inline-flex items-center gap-1 underline decoration-dotted" aria-label={`${trialIds.length} ${trialIds.length === 1 ? "trial" : "trials"}`}
                    aria-expanded={expanded.has(groupKey)} onClick={() => {
                      if (!expanded.has(groupKey)) onShowAllRounds?.();
                      setExpanded((current) => {
                        const next = new Set(current);
                        if (next.has(groupKey)) next.delete(groupKey); else next.add(groupKey);
                        return next;
                      });
                    }}>
                    {expanded.has(groupKey) ? <ChevronDown size={12} aria-hidden /> : <ChevronRight size={12} aria-hidden />}{trialIds.length}
                  </button> : trialIds.length}</td>
                <td className="px-3 py-2">
                  {!child && trialIds.length > 0 ? <>
                    {bestLoading ? <span>{details.error ? "Usage not loaded" : "Loading usage…"}</span> : <RunTokens metrics={bestUsage.retainedMetrics} counters={[bestUsage]} />}
                  </> : <RunTokens metrics={row.retainedMetrics} counters={[row]} />}
                </td>
                <td className="px-3 py-2">
                  {!child && trialIds.length > 0 ? <>
                    {bestLoading ? <span>{details.error ? "Usage not loaded" : "Loading usage…"}</span> : <span title={costTitle}>{retainedCostLabel(bestUsage.costUsd, bestUsage.retainedMetrics, "Not recorded", false)}</span>}
                  </> : <span title={costTitle}>{retainedCostLabel(row.costUsd, row.retainedMetrics, "Not recorded", false)}</span>}
                </td>
                <td className="px-3 py-2">
                  {child ? <div className="flex flex-col items-start gap-1">
                      {detailsState === "available" ? <Link href={`/trials/${trialId}`} className="whitespace-nowrap underline">View trial {index}</Link> : <span className="text-faint">{detailsState === "unavailable" ? "Trial details unavailable" : details.error ? "Trial details not loaded" : "Loading trial details…"}</span>}
                      {grouped && firstTrialByJob.get(row.jobId) === trialId ? <RunDeleteMenu run={trials.get(trialId)!} /> : null}
                    </div> : <div className="flex flex-col items-start gap-1">
                      {trialIds.length === 1 && trialIds[0] ? <Link href={`/trials/${trialIds[0]}`} className="whitespace-nowrap underline">View run</Link> : null}
                      {!grouped ? <RunDeleteMenu run={first} /> : null}
                    </div>}
                </td>
              </tr>;
            })}</Fragment>;
          })}
        </tbody>
      </table>
    </div>
  );
}
