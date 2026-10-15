"use client";

import { Fragment, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { frozenValuesLabel } from "@/lib/leaderboard-format";
import { configurationModelLabel } from "@/lib/self-hosted";
import { retainedCostLabel, retainedRunCostsLabel, retainedRunMetrics, retainedTokenLabel, type RetainedMetrics } from "@/lib/retained-metrics";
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
function RunTokens({ metrics, counters }: { metrics?: RetainedMetrics | null; counters?: readonly { inputTokens?: number | null; cachedTokens?: number | null; outputTokens?: number | null }[] }) {
  if (!metrics) {
    const keys = ["inputTokens", "outputTokens", "cachedTokens"] as const;
    const counts = keys.map((key) => {
      const known = counters?.flatMap((value) => value[key] != null ? [value[key]!] : []) ?? [];
      return { value: known.length ? known.reduce((sum, value) => sum + value, 0) : null, partial: known.length !== counters?.length };
    });
    if (counts.every(({ value }) => value === null)) return <span aria-label="Token usage not recorded">—</span>;
    const total = counts[0].value !== null && counts[1].value !== null ? counts[0].value + counts[1].value : null;
    const partial = counts[0].partial || counts[1].partial;
    return <details className="min-w-32 max-w-56" title="Total is input plus output; cached input is already included in input.">
      <summary className="cursor-pointer">{total === null ? "Total not recorded" : `${total.toLocaleString("en-US")} total${partial ? " · partial" : ""}`}</summary>
      {["Input", "Output", "Cached input"].map((label, index) => <div key={label} className="text-muted">{label}: {counts[index].value?.toLocaleString("en-US") ?? "—"}{counts[index].value !== null && counts[index].partial ? " · partial" : ""}</div>)}
    </details>;
  }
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
          {completedRunGroups(runs, groupRounds).map(([groupKey, members]) => {
            const grouped = members.length > 1;
            const trials = new Map<string, Run>();
            for (const member of members) {
              for (const id of member.trialIds) if (!trials.has(id)) trials.set(id, member);
            }
            const trialIds = [...trials.keys()];
            const first = members[0];
            const rewards = members.flatMap((member) => member.reward === null ? [] : [member.reward]);
            const run = grouped ? { ...first, skillOverlay: undefined, modelLoadSettings: undefined, modelParallelSlots: undefined, trialIds, retainedMetrics: retainedRunMetrics(members),
              trialRewards: Object.assign({}, ...members.map((member) => member.trialRewards)),
              reward: rewards.length ? Math.max(...rewards) : null } : first;
            const expandable = trialIds.length > 1 || (groupRounds && groupKey !== first.jobId && moreRoundsAvailable);
            const rows = [{ run, trialId: null as string | null }, ...(expanded.has(groupKey) ? trialIds.map((trialId) => {
              const owner = trials.get(trialId)!;
              const evidence = owner.trialSummaries?.[trialId];
              return { trialId, run: {
                ...owner, reward: owner.trialRewards?.[trialId] ?? null,
                startedAt: evidence?.started_at ?? null, finishedAt: evidence?.finished_at ?? null,
                model: evidence?.model ?? null, agent: evidence ? `${evidence.agent}${evidence.agent_version ? ` ${evidence.agent_version}` : ""}` : null,
                reasoningEfforts: evidence?.reasoning_efforts ?? [],
                modelSampling: undefined, modelQuantization: undefined, modelLoadSettings: undefined, modelParallelSlots: undefined,
                costUsd: evidence?.cost_usd ?? null, retainedMetrics: evidence?.retained_metrics ?? null,
                inputTokens: evidence?.n_input_tokens, cachedTokens: evidence?.n_cache_tokens, outputTokens: evidence?.n_output_tokens,
              } };
            }) : [])];
            return <Fragment key={groupKey}>{rows.map(({ run: row, trialId }, index) => {
              const child = trialId !== null;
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
                  <span title={grouped && !child ? undefined : child ? "Trial start to completion." : "Run start to completion, including setup, waits, and grading."} aria-label={(!grouped || child) && runtime === null ? "Run elapsed not recorded" : undefined}>{grouped && !child ? `${trialIds.length} ${moreRoundsAvailable ? "loaded rounds" : "rounds"}` : runtime ?? "—"}</span>
                  {(!grouped || child) && queued !== null ? <div className="text-muted" title="Submission to run start; separate from run elapsed time.">Queued: {queued}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">
                  {child ? row.model ?? "—" : runModelLabel(row)}
                  {!child && runSamplingLabel(row) ? <div>{runSamplingLabel(row)}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">{child ? row.agent ?? "—" : runHarnessLabel(row)}</td>
                <td className="px-3 py-2 text-muted">{child ? row.reasoningEfforts?.join(" + ") || "—" : runReasoningLabel(row)}</td>
                {showConfiguration ? <td className="px-3 py-2 text-muted">
                  {(row.evaluationConfigurationUnresolvedCount ?? 0) > 0 ? (
                    <span aria-label="Evaluation configuration unresolved; not comparable">
                      Not comparable
                    </span>
                  ) : row.evaluationConfigurations?.length ? (
                    "Configuration recorded"
                  ) : (
                    "Configuration unavailable"
                  )}
                  {runContinuationLabel(row) ? (
                    <div>{runContinuationLabel(row)}</div>
                  ) : null}
                  {runSkillOverlayLabel(row) ? <div>{runSkillOverlayLabel(row)}</div> : null}
                </td> : null}
                <td className="px-3 py-2 text-ok">{row.reward?.toFixed(2) ?? "—"}{grouped && !child && moreRoundsAvailable ? " · partial history" : ""}</td>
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
                <td className="px-3 py-2"><RunTokens metrics={row.retainedMetrics} counters={child ? [row] : members} /></td>
                <td className="px-3 py-2">
                  <span title={grouped && !child ? undefined : [retainedCostLabel(row.costUsd, row.retainedMetrics), row.retainedMetrics?.pricing_basis].filter(Boolean).join(" — ")}>{grouped && !child ? retainedRunCostsLabel(members) : retainedCostLabel(row.costUsd, row.retainedMetrics, "Not recorded", false)}{grouped && !child && moreRoundsAvailable ? " · partial history" : ""}</span>
                </td>
                <td className="px-3 py-2">
                  {child ? <Link href={`/trials/${trialId}`} className="whitespace-nowrap underline">View trial {index}</Link>
                    : <div className="flex flex-col items-start gap-1">
                      {!expandable && trialIds[0] ? <Link href={`/trials/${trialIds[0]}`} className="whitespace-nowrap underline">View run</Link> : null}
                      {members.map((member) => <RunDeleteMenu key={member.jobId} run={member} />)}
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
