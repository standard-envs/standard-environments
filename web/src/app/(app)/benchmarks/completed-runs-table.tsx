import Link from "next/link";

import type {
  EvaluationConfiguration,
  Run,
  SelfHostedReasoning,
} from "@/data/runs-client";
import { formatDuration, formatViewerTimestamp } from "@/lib/utils";
import { skillOverlayName } from "@/data/run-skill-overlay";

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
  return run.modelReasoning ? modelDefaultLabel(run.modelReasoning) : "provider default";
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
    (configuration) => `${configuration.modelProvider}/${configuration.modelName}`,
    (configuration) =>
      `${configuration.modelProvider}/${configuration.modelName}${configuration.modelQuantization ? ` · ${configuration.modelQuantization}` : ""}`,
    withQuant(run.model, run.modelQuantization),
  ) ?? "—";
}

/** Frozen values as "name value" pairs; an argument list reads as it was typed. */
export function frozenValuesLabel(
  values: Readonly<Record<string, number | string | readonly string[]>>,
): string[] {
  return Object.entries(values).map(
    ([name, value]) => `${name} ${typeof value === "object" ? value.join(" ") : value}`,
  );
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

/** Every reasoning effort the run's configurations and config name, each once. */
export function runReasoningLabel(run: Run): string {
  const efforts = [
    ...(run.evaluationConfigurations ?? []).map((configuration) =>
      effortLabel(configuration.reasoningEffort, run),
    ),
    ...(run.reasoningEfforts ?? []).map((value) => effortLabel(value, run)),
  ];
  return [...new Set(efforts)].join(" + ") || "—";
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

/** Completed runs as a table; with `currentTaskId`, a Version column marks each run's version. */
export function CompletedRunsTable({
  runs,
  ariaLabel,
  showTask = false,
  currentTaskId,
}: {
  runs: readonly Run[];
  ariaLabel: string;
  showTask?: boolean;
  /** Set for one task's runs across its versions: each row names the version it ran. */
  currentTaskId?: string;
}) {
  const headings = [
    "Date ran",
    ...(showTask ? ["Task"] : []),
    ...(currentTaskId ? ["Version"] : []),
    "Runtime",
    "Model",
    "Harness",
    "Reasoning",
    "Configuration",
    "Best grade",
    "Trials",
    "Cost",
    "Details",
  ];
  return (
    <div className="overflow-x-auto">
      <table aria-label={ariaLabel} className="w-full text-left">
        <thead>
          <tr className="border-b border-border-soft text-faint">
            {headings.map((heading) => (
              <th key={heading} scope="col" className="px-3 py-2 font-normal">
                {heading}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {runs.map((run) => {
            const date = run.startedAt ?? run.submittedAt;
            const runtime = run.startedAt && run.finishedAt
              ? formatDuration(
                  Math.max(
                    0,
                    Date.parse(run.finishedAt) - Date.parse(run.startedAt),
                  ),
                )
              : "—";
            return (
              <tr key={run.jobId} className="border-b border-border-soft align-top">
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
                {currentTaskId ? (
                  <td className="whitespace-nowrap px-3 py-2">
                    {run.taskVersion === null ? "—" : `v${run.taskVersion}`}
                    {run.taskId === currentTaskId ? (
                      <span className="text-faint"> · this version</span>
                    ) : null}
                  </td>
                ) : null}
                <td className="whitespace-nowrap px-3 py-2">{runtime}</td>
                <td className="px-3 py-2 text-muted">
                  {runModelLabel(run)}
                  {runSamplingLabel(run) ? <div>{runSamplingLabel(run)}</div> : null}
                </td>
                <td className="px-3 py-2 text-muted">{runHarnessLabel(run)}</td>
                <td className="px-3 py-2 text-muted">{runReasoningLabel(run)}</td>
                <td className="px-3 py-2 text-muted">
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
                </td>
                <td className="px-3 py-2 text-ok">{run.reward?.toFixed(2) ?? "—"}</td>
                <td className="px-3 py-2">{run.trialIds.length}</td>
                <td className="px-3 py-2">
                  {run.costUsd === null ? "—" : `$${run.costUsd.toFixed(2)}`}
                </td>
                <td className="px-3 py-2">
                  <div className="flex flex-wrap gap-2">
                    {run.trialIds.map((trialId, index) => (
                      <Link
                        key={trialId}
                        href={`/trials/${trialId}`}
                        className="whitespace-nowrap underline"
                      >
                        {run.trialIds.length === 1 ? "View run" : `Trial ${index + 1}`}
                      </Link>
                    ))}
                  </div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
