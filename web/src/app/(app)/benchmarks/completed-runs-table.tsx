"use client";

import { Fragment, useState } from "react";
import { ChevronDown, ChevronRight } from "lucide-react";
import { frozenValuesLabel } from "@/lib/leaderboard-format";
import { configurationModelLabel } from "@/lib/self-hosted";
import { retainedRunTokenCounts, type RetainedMetrics } from "@/lib/retained-metrics";
import { RowLink } from "@/components/ui/row-link";
import { FOUR_ROW_SCROLL_DEFAULT_ROWS } from "@/components/four-row-scroll";
import { OrgSlot, rawTitle } from "@/components/task-label";
import { usePersonNames } from "@/data/person-names-hooks";
import { taskPageHref } from "@/lib/task-links";

import {
  configurationTotalKey,
  displayRunModels,
  importedComparison,
  importedFromWire,
  type ConfigurationTotal,
  type EvaluationConfiguration,
  type Run,
  type SelfHostedReasoning,
} from "@/data/runs-client";
import { formatDuration, formatViewerTimestamp } from "@/lib/utils";
import { skillOverlayName } from "@/data/run-skill-overlay";
import { ImportedLabel, importedPoints, runCostLabel } from "@/components/imported-run";
import { PreferenceOrReward } from "@/components/preference-or-reward";
import { PreferenceVotesRow } from "@/components/preference-votes";
import { combinedPreference, soleTrialId } from "@/lib/human-preference";
import { RunDeleteMenu } from "@/components/run-delete";
import { useRunTrialSummaries } from "@/data/runs-hooks";
import { useIdentity } from "@/lib/identity";
import { Button } from "@/components/ui/button";
import { DEFAULT_EFFORT_LABEL, NO_OWN_EFFORT, PROVIDER_DEFAULT } from "@/lib/effort-label";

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
  if (value !== PROVIDER_DEFAULT) return value;
  const frozen = run.modelSampling?.[REASONING];
  if (typeof frozen === "string") return frozen;
  return run.modelReasoning ? modelDefaultLabel(run.modelReasoning) : DEFAULT_EFFORT_LABEL;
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

/** Prefer retained efforts; use evaluated configuration when no effort was recorded.
 *  A team's or a control run's configuration names none. */
export function runReasoningLabel(run: Run): string {
  const retained = run.reasoningEfforts ?? [];
  const efforts = retained.length > 0 ? retained : (run.evaluationConfigurations ?? [])
    .filter((configuration) => !NO_OWN_EFFORT.has(configuration.harness)).map((configuration) => configuration.reasoningEffort);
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

/** The best-graded loaded trial, for a row the server sent no total for. */
function bestLoadedTrial(members: readonly Run[]): { id: string; reward: number } | null {
  let best: { id: string; reward: number } | null = null;
  for (const member of members) {
    for (const id of member.trialIds) {
      const reward = member.trialRewards?.[id];
      if (typeof reward === "number" && Number.isFinite(reward)
        && (!best || reward > best.reward || (reward === best.reward && id.localeCompare(best.id) < 0))) best = { id, reward };
    }
  }
  return best;
}

/** The digest a run is totalled under: its one proven configuration, or its import's comparison. */
function runDigest(run: Run): string | null {
  if (run.individualTrials?.length) return null;
  const configs = run.evaluationConfigurations ?? [];
  return configs.length === 1 && !run.evaluationConfigurationUnresolvedCount ? configs[0].digest : importedComparison(run);
}

/** The server's total for a group of one configuration, under the key it uses. */
function groupTotal(members: readonly Run[], totals: ReadonlyMap<string, ConfigurationTotal> | undefined) {
  const run = members[0];
  const digest = runDigest(run);
  return run.taskId && digest ? totals?.get(configurationTotalKey(run.taskId, digest)) : undefined;
}

/** Keep the configurations and grades of the trials left in a split run. */
function trialSubset(run: Run, trialIds: string[], individual: boolean): Run {
  const digests = trialIds.map((id) => run.splitConfigurations?.[id]);
  const configs = run.evaluationConfigurations?.filter((config) => digests.includes(config.digest)) ?? [];
  const trialRewards = Object.fromEntries(trialIds.map((id) => [id, run.trialRewards?.[id] ?? null]));
  return {
    ...run, trialIds, trialRewards, individualTrials: individual ? trialIds : [],
    model: null, agent: null, reasoningEfforts: [], modelQuantization: undefined,
    modelSampling: undefined, modelReasoning: undefined, modelLoadSettings: undefined, modelParallelSlots: undefined,
    reward: null, humanPreference: undefined, evaluationConfigurations: configs,
    evaluationConfigurationUnresolvedCount: digests.filter((digest) => !configs.some((c) => c.digest === digest)).length,
  };
}

/** Combine only proven matching configurations of the same task version. */
function completedRunGroups(runs: readonly Run[], enabled: boolean): [string, Run[]][] {
  const groups = new Map<string, Run[]>();
  for (let run of runs) {
    if (enabled && run.individualTrials?.length) {
      const individual = new Set(run.individualTrials);
      for (const id of individual) {
        groups.set(`trial:${id}`, [run.trialIds.length === 1 ? run : trialSubset(run, [id], true)]);
      }
      const remaining = run.trialIds.filter((id) => !individual.has(id));
      if (!remaining.length) continue;
      run = trialSubset(run, remaining, false);
    }
    // The public digest is the configuration the server totals: it carries skill content,
    // frozen sampling and the continuation class, so rows and totals share one identity.
    // Review finding shown invalid: no versionless import needs the executed digest here. The importer
    // compares only an import with a version (`comparable` in task_history.py), so its `comparison` is null.
    const digest = runDigest(run);
    const key = enabled && run.taskId && run.taskVersion !== null && digest
      ? JSON.stringify([run.taskId, run.taskVersion, digest])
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
  totals,
  gradeCounts = {},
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
  /** Totals per configuration over the viewer's eligible trials. */
  totals?: ReadonlyMap<string, ConfigurationTotal>;
  /** Trials graded more than once, with their grade counts. */
  gradeCounts?: Readonly<Record<string, number>>;
  onShowAllRounds?: () => void;
  active?: boolean;
}) {
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set());
  const [settingsShown, setSettingsShown] = useState<Set<string>>(() => new Set());
  const [votesShown, setVotesShown] = useState<Set<string>>(() => new Set());
  /** Open or close the votes row under one table row, keyed as that row is. */
  const toggleVotes = (key: string) => setVotesShown((current) => {
    const next = new Set(current);
    if (next.has(key)) next.delete(key); else next.add(key);
    return next;
  });
  const [passRateStart, setPassRateStart] = useState(0);
  const { identity } = useIdentity();
  const people = usePersonNames(showTask ? runs.flatMap((row) => (row.org ? [row.org] : [])) : []);
  const groups = completedRunGroups(runs, groupRounds);
  const totalByGroup = new Map(groups.map(([key, members]) => [key, groupRounds ? groupTotal(members, totals) : undefined]));
  const bestByGroup = new Map(groups.map(([key, members]) => {
    const total = totalByGroup.get(key);
    const loaded = total ? null : bestLoadedTrial(members);
    return [key, total ? { id: total.bestTrialId, reward: total.bestReward } : { id: loaded?.id ?? null, reward: loaded?.reward ?? null }];
  }));
  const bestTrialIdsByGroup = new Map(groups.map(([key, members]) => {
    const id = bestByGroup.get(key)?.id;
    const owner = id ? members.find((member) => member.trialIds.includes(id)) : undefined;
    // The best trial may sit on a run not loaded yet; its summary is read by id.
    return [key, id && (!owner || (owner.trialSummariesDeferred && !owner.trialSummaries?.[id])) ? [id] : []] as const;
  }));
  const expandedTrialIdsByGroup = new Map(groups.map(([key, members]) => [key, expanded.has(key)
    ? members.filter((member) => member.trialSummariesDeferred).flatMap((member) => member.trialIds.filter((id) => !member.trialSummaries?.[id]))
    : []] as const));
  const bestTrialIds = groups.flatMap(([key]) => bestTrialIdsByGroup.get(key) ?? []);
  const expandedTrialIds = groups.flatMap(([key]) => expandedTrialIdsByGroup.get(key) ?? []);
  const requestedTrialIds = [...new Set([...bestTrialIds, ...expandedTrialIds])];
  const priorityTrialIds = groups.slice(0, FOUR_ROW_SCROLL_DEFAULT_ROWS)
    .flatMap(([key]) => [...(bestTrialIdsByGroup.get(key) ?? []), ...(expandedTrialIdsByGroup.get(key) ?? [])]);
  const details = useRunTrialSummaries(identity.userId, active ? requestedTrialIds : [], active ? priorityTrialIds : []);
  const ladder = [...new Set([...totalByGroup.values()].flatMap((total) => Object.keys(total?.passAtK ?? {}).map(Number)))]
    .sort((a, b) => a - b);
  const rateStart = Math.min(passRateStart, Math.max(0, Math.floor((ladder.length - 1) / PASS_RATE_COLUMNS) * PASS_RATE_COLUMNS));
  const ks = ladder.slice(rateStart, rateStart + PASS_RATE_COLUMNS);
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
      {ladder.length > PASS_RATE_COLUMNS ? <div role="group" aria-label={`${ariaLabel} pass rates`} className="flex items-center gap-3 py-2">
        <Button size="sm" disabled={rateStart === 0} onClick={() => setPassRateStart(rateStart - PASS_RATE_COLUMNS)}>Previous pass rates</Button>
        <span role="status">pass@{ks[0]}–pass@{ks[ks.length - 1]} of pass@{ladder[ladder.length - 1]}</span>
        <Button size="sm" disabled={rateStart + ks.length >= ladder.length} onClick={() => setPassRateStart(rateStart + PASS_RATE_COLUMNS)}>Next pass rates</Button>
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
            const total = totalByGroup.get(groupKey);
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
            const count = total?.trialCount ?? trialIds.length;
            // A summary row whenever the configuration holds more than this one run's trials.
            const grouped = members.length > 1 || count > trialIds.length;
            const { id: bestId, reward: bestReward } = bestByGroup.get(groupKey) ?? { id: null, reward: null };
            const bestOwner = bestId ? members.find((member) => member.trialIds.includes(bestId)) : undefined;
            const evidence = bestId ? bestOwner?.trialSummaries?.[bestId] ?? details.summaries[bestId] : null;
            // Only a best trial still being read is loading; a loaded run's missing entry is not recorded.
            const bestLoading = bestId !== null && !evidence && !(bestId in details.summaries)
              && (!bestOwner || Boolean(bestOwner.trialSummariesDeferred));
            // A group row shows its best attempt's points, from its summary while its run is not loaded;
            // a label is about one attempt, so it stays on that trial's row.
            const bestImport = bestOwner ? bestOwner.imported : importedFromWire(evidence?.imported);
            const imported = !grouped ? first.imported : bestImport && { ...bestImport, label: null };
            const bestUsage = {
              imported,
              retainedMetrics: evidence?.retained_metrics ?? null, costUsd: evidence?.cost_usd ?? null,
              inputTokens: evidence?.n_input_tokens, cachedTokens: evidence?.n_cache_tokens, outputTokens: evidence?.n_output_tokens,
            };
            // Votes sum only once every run of the configuration is loaded, never a page of them.
            const run = grouped ? { ...first, skillOverlay: undefined, modelLoadSettings: undefined, modelParallelSlots: undefined,
              humanPreference: count === trialIds.length ? combinedPreference(members.map((member) => member.humanPreference)) : undefined, trialIds,
              trialRewards: Object.assign({}, ...members.map((member) => member.trialRewards)),
              imported, reward: bestReward } : { ...first, reward: bestReward ?? first.reward };
            // A configuration row sums its runs' votes; each run's own votes open on its row.
            const voteTrialId = grouped ? null : soleTrialId(run.trialIds);
            // A regraded import lists no trial of its own any more, and still opens the one it has.
            const openTrialId = trialIds.length === 1 ? trialIds[0] : trialIds.length === 0 ? first.imported?.trialId : undefined;
            const expandable = count > 1 || expanded.has(groupKey);
            // Review: keep the trial projection beside the single shared column renderer.
            // A one-use wrapper would add indirection without changing the tested column contract.
            const rows = [{ run, trialId: null as string | null, detailsState: "available" }, ...(expanded.has(groupKey) ? trialIds.map((trialId) => {
              const owner = trials.get(trialId)!;
              const evidence = owner.trialSummaries?.[trialId] ?? details.summaries[trialId];
              const loaded = !owner.trialSummariesDeferred || trialId in details.summaries;
              return { trialId, detailsState: evidence ? "available" : loaded ? "unavailable" : "loading", run: {
                ...owner, reward: evidence ? owner.trialRewards?.[trialId] ?? null : null,
                humanPreference: soleTrialId(owner.trialIds) === trialId ? owner.humanPreference : undefined,
                startedAt: evidence?.started_at ?? null, finishedAt: evidence?.finished_at ?? null,
                model: owner.imported ? owner.model : evidence?.model ?? null, agent: evidence ? `${evidence.agent}${evidence.agent_version ? ` ${evidence.agent_version}` : ""}` : null,
                reasoningEfforts: evidence?.reasoning_efforts ?? [],
                costUsd: evidence?.cost_usd ?? null, retainedMetrics: evidence?.retained_metrics ?? null,
                inputTokens: evidence?.n_input_tokens, cachedTokens: evidence?.n_cache_tokens, outputTokens: evidence?.n_output_tokens,
              } };
            }) : [])];
            return <Fragment key={groupKey}>{rows.map(({ run: row, trialId, detailsState }, index) => {
              const child = trialId !== null;
              // A trial row is its run's own row, so it opens that run's votes beneath it.
              const votesKey = child ? `${groupKey}/${trialId}` : groupKey;
              const votesTrial = child ? trialId : voteTrialId;
              // Review: missing best-trial evidence stays unknown; job totals cannot attribute usage to a trial.
              const usage = !child && (trialIds.length > 0 || bestId !== null) ? bestUsage : row;
              const grades = gradeCounts[child ? trialId : !grouped && trialIds.length === 1 ? trialIds[0] : ""];
              const costTitle = [runCostLabel(usage), usage.retainedMetrics?.pricing_basis].filter(Boolean).join(" — ");
              const missingVersion = row.imported ? "Version unknown" : "—";
              const date = child ? row.startedAt : row.startedAt ?? row.submittedAt;
              const runtime = elapsedLabel(row.startedAt, row.finishedAt);
              const queued = child ? null : elapsedLabel(row.submittedAt, row.startedAt);
              return <Fragment key={trialId ?? "summary"}><tr data-trial-row={child ? trialId : undefined}
                className={`border-b border-border-soft align-top${child ? " bg-elev" : ""}`}>
                <td className={`whitespace-nowrap py-2 pr-3 ${child ? "border-l-2 border-border pl-6" : "px-3"}`}>
                  {child ? <div className="text-faint">Trial {index}</div> : null}
                  {date ? <time dateTime={date} suppressHydrationWarning>{formatViewerTimestamp(date)}</time> : "—"}
                </td>
                {showTask ? (
                  <td className="px-3 py-2">
                    {row.taskId ? (
                      <RowLink
                        href={taskPageHref(row.taskId)}
                        className="whitespace-nowrap underline"
                        title={row.org && row.taskName ? rawTitle(row.org, row.taskName, people.data) : undefined}
                      >
                        {row.org ? <><OrgSlot org={row.org} people={people.data} />/</> : ""}{row.taskName ?? row.taskId}
                      </RowLink>
                    ) : row.taskName ?? "—"}
                  </td>
                ) : null}
                {showVersion ? (
                  <td className="whitespace-nowrap px-3 py-2">
                    {row.taskVersion !== null ? `v${row.taskVersion}`
                      : row.imported?.executed ? <span title={row.imported.executed}>{row.imported.executed.slice(7, 15)}</span> : missingVersion}
                  </td>
                ) : null}
                <td className="whitespace-nowrap px-3 py-2">
                  <span title={grouped && !child ? undefined : child ? "Trial start to completion." : "Run start to completion, including setup, waits, and grading."} aria-label={(!grouped || child) && runtime === null ? "Run elapsed not recorded" : undefined}>{grouped && !child ? `${count} rounds` : runtime ?? "—"}</span>
                  {(!grouped || child) && queued !== null ? <div className="text-muted" title="Submission to run start; separate from run elapsed time.">Queued: {queued}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">
                  {child ? displayRunModels(row.model) ?? "—" : <ModelCell model={runModelLabel(row)} settings={runSamplingLabel(row)}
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
                <td className="px-3 py-2 text-ok"><PreferenceOrReward preference={row.humanPreference} trialId={votesTrial} reward={row.reward}
                  votes={votesTrial ? { shown: votesShown.has(votesKey), onToggle: () => toggleVotes(votesKey) } : undefined}>{row.imported ? row.status === "failed" ? "error" : importedPoints(row.imported) : row.reward?.toFixed(2) ?? "—"}</PreferenceOrReward><ImportedLabel imported={row.imported} />{grades && grades > 1 ? <span className="text-muted"> · {grades} grades</span> : null}</td>
                {child
                  ? ks.length > 0 ? <td className="px-3 py-2" colSpan={ks.length}>—</td> : null
                  : ks.map((k) => <td key={k} className="px-3 py-2" title="Solved runs (reward 1.0, or the dataset's pass measure) over the graded trials counted for this configuration.">
                    {total?.passAtK[String(k)] !== undefined ? `${(total.passAtK[String(k)] * 100).toFixed(2)}%` : "—"}
                  </td>)}
                <td className="px-3 py-2">{child ? 1 : expandable ? <button type="button"
                    className="inline-flex items-center gap-1 underline decoration-dotted" aria-label={`${count} ${count === 1 ? "trial" : "trials"}`}
                    aria-expanded={expanded.has(groupKey)} onClick={() => {
                      if (!expanded.has(groupKey)) onShowAllRounds?.();
                      setExpanded((current) => {
                        const next = new Set(current);
                        if (next.has(groupKey)) next.delete(groupKey); else next.add(groupKey);
                        return next;
                      });
                    }}>
                    {expanded.has(groupKey) ? <ChevronDown size={12} aria-hidden /> : <ChevronRight size={12} aria-hidden />}{count}
                  </button> : count}</td>
                <td className="px-3 py-2">
                  {!child && (trialIds.length > 0 || bestId !== null) ? <>
                    {bestLoading ? <span>{details.error ? "Usage not loaded" : "Loading usage…"}</span> : <RunTokens metrics={bestUsage.retainedMetrics} counters={[bestUsage]} />}
                  </> : <RunTokens metrics={row.retainedMetrics} counters={[row]} />}
                </td>
                <td className="px-3 py-2">
                  {!child && (trialIds.length > 0 || bestId !== null) ? <>
                    {bestLoading ? <span>{details.error ? "Usage not loaded" : "Loading usage…"}</span> : <span title={costTitle}>{runCostLabel(bestUsage, "Not recorded", false)}</span>}
                  </> : <span title={costTitle}>{runCostLabel(row, "Not recorded", false)}</span>}
                </td>
                <td className="px-3 py-2">
                  {child ? <div className="flex flex-col items-start gap-1">
                      {detailsState === "available" ? <RowLink href={`/trials/${trialId}`} className="whitespace-nowrap underline">View trial {index}</RowLink> : <span className="text-faint">{detailsState === "unavailable" ? "Trial details unavailable" : details.error ? "Trial details not loaded" : "Loading trial details…"}</span>}
                      {grouped && firstTrialByJob.get(row.jobId) === trialId ? <RunDeleteMenu run={trials.get(trialId)!} /> : null}
                    </div> : <div className="flex flex-col items-start gap-1">
                      {openTrialId ? <RowLink href={`/trials/${openTrialId}`} className="whitespace-nowrap underline">View run</RowLink> : null}
                      {!grouped ? <RunDeleteMenu run={first} /> : null}
                    </div>}
                </td>
              </tr>{votesTrial && votesShown.has(votesKey) ? <PreferenceVotesRow trialId={votesTrial} colSpan={headings.length} /> : null}</Fragment>;
            })}</Fragment>;
          })}
        </tbody>
      </table>
    </div>
  );
}
