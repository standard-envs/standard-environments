"use client";

import type { QaContext } from "@/data/task-qa-client";
import { configurationModelLabel } from "@/lib/self-hosted";
import { DEFAULT_EFFORT_LABEL, effortLabel } from "@/lib/effort-label";

/** A count with its noun in the singular when it is one. */
const count = (n: number, noun: string) => `${n} ${noun}${n === 1 ? "" : "s"}`;

/** Show frozen group identity, reasoning rows and exact run membership. */
export function AnalyzeSelection({ context }: { context: QaContext }) {
  const selection = context.analyze_selection;
  const snapshot = context.analyze_snapshot;
  if (!selection || !snapshot) return null;
  return <div className="space-y-2 text-sm" aria-label="Analyze evidence selection">
    <p><strong>{snapshot.group_name}</strong> · {count(context.group_ids.length, "run")} · {count(context.trial_ids?.length ?? 0, "graded attempt")}</p>
    {snapshot.rows.map((row) => <details key={row.id}>
      <summary>{row.model_group ? `${row.model_group} · ` : ""}{configurationModelLabel(row.configuration.model_provider, row.configuration.model_name)} · {effortLabel({ reasoningEffort: row.configuration.reasoning_effort, effectiveReasoningEffort: row.configuration.effective_reasoning_effort }) || DEFAULT_EFFORT_LABEL} · {count(row.trial_ids.length, "attempt")}</summary>
      <p className="text-xs text-muted">{row.configuration.model_provider} · {row.configuration.harness}@{row.configuration.harness_version ?? "unspecified"}</p>
      <ul className="text-xs">{row.run_ids.map((id) => <li key={id}>Run {id}</li>)}</ul>
    </details>)}
  </div>;
}
