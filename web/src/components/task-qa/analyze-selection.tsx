"use client";

import type { QaContext } from "@/data/task-qa-client";
import { displayModelName } from "@/lib/self-hosted";

/** Show frozen group identity, reasoning rows, baseline and exact run membership. */
export function AnalyzeSelection({ context }: { context: QaContext }) {
  const selection = context.analyze_selection;
  const snapshot = context.analyze_snapshot;
  if (!selection || !snapshot) return null;
  return <div className="space-y-2 text-sm" aria-label="Analyze evidence selection">
    <p><strong>{snapshot.group_name}</strong> · {context.group_ids.length} runs · {context.trial_ids?.length ?? 0} graded attempts</p>
    {snapshot.rows.map((row) => <details key={row.id}>
      <summary>{row.id === selection.baseline_id ? "Baseline · " : ""}{displayModelName(row.configuration.model_name)} · {row.configuration.reasoning_effort ?? "default effort"} · {row.trial_ids.length} attempts</summary>
      <p className="text-xs text-muted">{row.configuration.model_provider} · {row.configuration.harness}@{row.configuration.harness_version ?? "unspecified"}</p>
      <ul className="text-xs">{row.run_ids.map((id) => <li key={id}>Run {id}</li>)}</ul>
    </details>)}
  </div>;
}
