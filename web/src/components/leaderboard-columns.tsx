"use client";

import { useState } from "react";

/** Keep a table's visible columns for the lifetime of its mounted view. */
export function useLeaderboardColumns<Label extends string>() {
  const [hidden, setHidden] = useState<ReadonlySet<Label>>(() => new Set());
  /** Toggle one column without changing the others. */
  function toggle(label: Label) {
    setHidden((previous) => {
      const next = new Set(previous);
      if (next.has(label)) next.delete(label); else next.add(label);
      return next;
    });
  }
  return { hidden, toggle };
}

/** Let a viewer show or hide each column without changing the data. */
export function LeaderboardColumns<Label extends string>({ labels, hidden, toggle }: {
  labels: readonly Label[]; hidden: ReadonlySet<Label>; toggle: (label: Label) => void;
}) {
  return (
    <details className="relative ml-auto w-fit text-xs">
      <summary className="cursor-pointer rounded border border-border px-3 py-1.5 text-accent focus-visible:outline-2 focus-visible:outline-accent">Columns</summary>
      <div className="absolute right-0 z-20 mt-1 grid min-w-48 gap-1 rounded border border-border bg-panel p-3 shadow-lg">
        {labels.map((label) => (
          <label key={label} className="flex cursor-pointer items-center gap-2 whitespace-nowrap py-0.5 text-text">
            <input type="checkbox" checked={!hidden.has(label)} onChange={() => toggle(label)} />{label}
          </label>
        ))}
      </div>
    </details>
  );
}
