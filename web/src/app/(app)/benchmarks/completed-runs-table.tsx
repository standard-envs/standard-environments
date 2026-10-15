"use client";

import { Fragment, useState } from "react";
import { RowMenu } from "@/components/ui/row-menu";
import { FourRowScroll } from "@/components/four-row-scroll";
import { frozenValuesLabel } from "@/lib/leaderboard-format";
import { configurationModelLabel } from "@/lib/self-hosted";
import { retainedCostLabel, retainedRunCostsLabel, retainedTokenLabel, type RetainedMetrics } from "@/lib/retained-metrics";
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

/** The registry's name for the reasoning a self-hosted run froze. */
const REASONING = "reasoning";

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

/** A count is complete only when every expected trajectory supplied that category.
 * Recorded aggregate costs can be known independently of token inventory. */
function completeTokens(covered: number, metrics: RetainedMetrics): boolean {
  return metrics.total_trajectories > 0 && covered === metrics.total_trajectories
    && !metrics.missing_trajectory_inventory;
}

/** Each subtotal keeps its own coverage; cache and reasoning are not added again. */
function RunTokens({ metrics }: { metrics?: RetainedMetrics | null }) {
  if (!metrics) return <span aria-label="Token usage not recorded">—</span>;
  const input = metrics.known_prompt_tokens;
  const output = metrics.known_completion_tokens;
  const total = input !== null && output !== null ? input + output : null;
  const complete = completeTokens(metrics.prompt_tokens_covered_trajectories, metrics)
    && completeTokens(metrics.completion_tokens_covered_trajectories, metrics);
  const counts = [
    ["Input", "prompt", input, metrics.prompt_tokens_covered_trajectories],
    ["Output", "completion", output, metrics.completion_tokens_covered_trajectories],
    ["Cached input", "cached", metrics.known_cached_tokens, metrics.cached_tokens_covered_trajectories],
  ] as const;
  return (
    <details className="min-w-32 max-w-56" title="Total is input plus output. Cached input is included in input; reasoning tokens are included in output.">
      <summary className="cursor-pointer">{total === null ? "Total not recorded" : `${total.toLocaleString("en-US")} total${complete ? "" : " · partial"}`}</summary>
      {counts.map(([label, kind, value, covered]) => (
        <div key={label} className="text-muted">
          {label}: {retainedTokenLabel(completeTokens(covered, metrics) ? value : null, metrics, kind)}
        </div>
      ))}
    </details>
  );
}

/** Whether a run's Configuration cell says anything: a resolved configuration, a continuation or an overlay. */
function hasConfigurationNote(run: Run): boolean {
  const resolved = (run.evaluationConfigurationUnresolvedCount ?? 0) === 0 && Boolean(run.evaluationConfigurations?.length);
  return resolved || Boolean(runContinuationLabel(run)) || Boolean(runSkillOverlayLabel(run));
}

/** Trial scores stay paired with their retained IDs; missing grades are never zero.
 * Singletons keep the established View run link name, with their score beside it. */
function RoundDetails({ run, onToggle, expanded, grouped = false, moreRoundsAvailable = false }: { run: Run; onToggle: () => void; expanded: boolean; grouped?: boolean; moreRoundsAvailable?: boolean }) {
  const items = run.trialIds.length > 1 || moreRoundsAvailable || expanded ? [{ label: expanded ? "Hide rounds" : "Show all rounds", onSelect: onToggle }] : [];
  return <div className="flex flex-col items-start gap-1">
    <div className="max-h-[4lh] overflow-auto">
      {run.trialIds.map((trialId, index) => <div key={trialId}>
        <Link href={`/trials/${trialId}`} className="whitespace-nowrap underline">
          {run.trialIds.length === 1 ? "View run" : `Trial ${index + 1} · ${run.trialRewards?.[trialId]?.toFixed(2) ?? "—"}`}
        </Link>
        {run.trialIds.length === 1 && <span> · {run.trialRewards?.[trialId]?.toFixed(2) ?? "—"}</span>}
      </div>)}
    </div>
    {grouped ? <RowMenu label="Actions for rounds" items={items} /> : <RunDeleteMenu run={run} items={items} />}
  </div>;
}

/** Combine only proven matching configurations of the same task version. */
function completedRunGroups(runs: readonly Run[], enabled: boolean): [string, Run[]][] {
  const groups = new Map<string, Run[]>();
  for (const run of runs) {
    const configs = run.evaluationConfigurations ?? [];
    // Eligible singletons use this same identity before siblings load; their open
    // disclosure therefore survives older pages or a newer matching job.
    const key = enabled && run.taskId && run.taskVersion !== null && configs.length === 1 && !run.evaluationConfigurationUnresolvedCount
      ? JSON.stringify([run.taskId, run.taskVersion, configs[0].digest, run.skillOverlay?.manifestDigest, run.continuation, run.modelSampling])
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
}) {
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  // Every row reading "Not comparable" or "unavailable" says nothing, so the column goes.
  const showConfiguration = runs.some(hasConfigurationNote);
  const headings = [
    "Date ran",
    ...(showTask ? ["Task"] : []),
    ...(showVersion ? ["Version"] : []),
    "Run elapsed",
    "Model",
    "Harness",
    "Reasoning",
    ...(showConfiguration ? ["Configuration"] : []),
    "Best grade",
    "Trials",
    "Tokens",
    "Cost",
    "Details",
  ];
  return (
    <div className={scrollContained ? undefined : "overflow-x-auto"}>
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
          {/* Grouping is opt-in; expanded jobs reuse these columns with grouping disabled.
              Keeping one renderer preserves cost, configuration and deletion behavior in both views. */}
          {completedRunGroups(runs, groupRounds).map(([groupKey, members]) => {
            const grouped = members.length > 1;
            const first = members[0];
            const rewards = members.flatMap((member) => member.reward === null ? [] : [member.reward]);
            const run = grouped ? { ...first, skillOverlay: undefined, modelLoadSettings: undefined, modelParallelSlots: undefined, trialIds: members.flatMap((member) => member.trialIds),
              trialRewards: Object.assign({}, ...members.map((member) => member.trialRewards)),
              reward: rewards.length ? Math.max(...rewards) : null } : first;
            const date = run.startedAt ?? run.submittedAt;
            const runtime = elapsedLabel(run.startedAt, run.finishedAt);
            const queued = elapsedLabel(run.submittedAt, run.startedAt);
            return (
              <Fragment key={groupKey}><tr className="border-b border-border-soft align-top">
                <td className="whitespace-nowrap px-3 py-2">
                  <time dateTime={date} suppressHydrationWarning>
                    {formatViewerTimestamp(date)}
                  </time>
                </td>
                {showTask ? (
                  <td className="px-3 py-2">
                    {run.taskId ? (
                      <Link
                        href={`/tasks/${run.taskId}/inspect`}
                        className="whitespace-nowrap underline"
                      >
                        {run.org ? `${run.org}/` : ""}{run.taskName ?? run.taskId}
                      </Link>
                    ) : run.taskName ?? "—"}
                  </td>
                ) : null}
                {showVersion ? (
                  <td className="whitespace-nowrap px-3 py-2">
                    {run.taskVersion === null ? "—" : `v${run.taskVersion}`}
                  </td>
                ) : null}
                <td className="whitespace-nowrap px-3 py-2">
                  <span title={grouped ? undefined : "Run start to completion, including setup, waits, and grading."} aria-label={!grouped && runtime === null ? "Run elapsed not recorded" : undefined}>{grouped ? `${run.trialIds.length} ${moreRoundsAvailable ? "loaded rounds" : "rounds"}` : runtime ?? "—"}</span>
                  {!grouped && queued !== null ? <div className="text-muted" title="Submission to run start; separate from run elapsed time.">Queued: {queued}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">
                  {runModelLabel(run)}
                  {runSamplingLabel(run) ? <div>{runSamplingLabel(run)}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">{runHarnessLabel(run)}</td>
                <td className="px-3 py-2 text-muted">{runReasoningLabel(run)}</td>
                {showConfiguration ? <td className="px-3 py-2 text-muted">
                  {(run.evaluationConfigurationUnresolvedCount ?? 0) > 0 ? (
                    <span aria-label="Evaluation configuration unresolved; not comparable">
                      Not comparable
                    </span>
                  ) : run.evaluationConfigurations?.length ? (
                    "Configuration recorded"
                  ) : (
                    "Configuration unavailable"
                  )}
                  {runContinuationLabel(run) ? (
                    <div>{runContinuationLabel(run)}</div>
                  ) : null}
                  {runSkillOverlayLabel(run) ? <div>{runSkillOverlayLabel(run)}</div> : null}
                </td> : null}
                <td className="px-3 py-2 text-ok">{run.reward?.toFixed(2) ?? "—"}{grouped && moreRoundsAvailable ? " · partial history" : ""}</td>
                <td className="px-3 py-2">{run.trialIds.length}</td>
                <td className="px-3 py-2">{grouped ? <span>See rounds</span> : <RunTokens metrics={run.retainedMetrics} />}</td>
                <td className="px-3 py-2">
                  <span title={grouped ? undefined : [retainedCostLabel(run.costUsd, run.retainedMetrics), run.retainedMetrics?.pricing_basis].filter(Boolean).join(" — ")}>{grouped ? retainedRunCostsLabel(members) : retainedCostLabel(run.costUsd, run.retainedMetrics, "Not recorded", false)}{grouped && moreRoundsAvailable ? " · partial history" : ""}</span>
                </td>
                <td className="px-3 py-2">
                  <RoundDetails run={run} grouped={grouped} moreRoundsAvailable={groupRounds && groupKey !== first.jobId && moreRoundsAvailable} expanded={expanded.has(groupKey)} onToggle={() => {
                    if (!expanded.has(groupKey)) onShowAllRounds?.();
                    setExpanded((current) => {
                    const next = new Set(current);
                    if (next.has(groupKey)) next.delete(groupKey); else next.add(groupKey);
                    return next;
                  });
                  }} />
                </td>
              </tr>
              {expanded.has(groupKey) && <tr data-round-expansion><td colSpan={headings.length} className="p-3">
                <FourRowScroll label="All rounds">
                  {grouped ? <CompletedRunsTable runs={members} ariaLabel="Individual rounds" scrollContained /> : <table className="w-full text-left" aria-label="Round scores">
                    <thead className="sticky top-0 bg-panel"><tr><th>Round</th><th>Score</th><th>Details</th></tr></thead>
                    <tbody>{run.trialIds.map((trialId, index) => <tr key={trialId} className="border-b border-border-soft">
                      <td className="py-2">{index + 1}</td><td>{run.trialRewards?.[trialId]?.toFixed(2) ?? "—"}</td>
                      <td><Link className="underline" href={`/trials/${trialId}`}>View round {index + 1}</Link></td>
                    </tr>)}</tbody>
                  </table>}
                </FourRowScroll>
              </td></tr>}
              </Fragment>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
