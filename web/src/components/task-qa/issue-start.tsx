"use client";

import type { QaIssueStart } from "@/data/task-qa-client";
import { evidenceCounts } from "./conversation";

/** What a refinement of one issue starts from, before a conversation exists. */
export function IssueStart({ start, error, creating, onStart, onCancel }: {
  start?: QaIssueStart;
  error?: string;
  creating: boolean;
  onStart: (start: QaIssueStart) => void;
  onCancel: () => void;
}) {
  return <section aria-label="Refine this issue" className="mx-auto w-full max-w-3xl space-y-4 p-6 text-sm">
    <h2 className="font-semibold">Refine this issue</h2>
    {error ? <p role="alert">{error}</p> : null}
    {!start && !error ? <p role="status">Loading the issue’s evidence…</p> : null}
    {start ? <>
      <p>{start.objective}</p>
      <p className="text-muted">{evidenceCounts(start.context)} selected. Its verdict lands on this issue once you run the change.</p>
    </> : null}
    <div className="flex gap-2">
      <button type="button" className="button-primary" disabled={!start || creating} onClick={() => start && onStart(start)}>Start refinement</button>
      <button type="button" className="button-secondary" disabled={creating} onClick={onCancel}>Cancel</button>
    </div>
  </section>;
}
