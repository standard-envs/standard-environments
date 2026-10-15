"use client";

import { useId, useState, type SyntheticEvent } from "react";

/** A readable two-line configuration with the complete label available by pointer or keyboard. */
export function ObservabilityLabel({ label, focusable = true }: { label: string; focusable?: boolean }) {
  const id = useId();
  const [name, ...details] = label.split(" · ");
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  /** Fix the tooltip above the label in viewport terms, so a scrolling panel cannot clip it. */
  function place(e: SyntheticEvent<HTMLElement>) { const r = e.currentTarget.getBoundingClientRect(); setAt({ left: r.left, top: r.top - 8 }); }
  return <span className="group relative block min-w-0" tabIndex={focusable ? 0 : undefined} aria-describedby={id} onMouseEnter={place} onFocus={place}>
    <span className="block truncate font-medium text-foreground">{name}</span>
    {details.length > 0 && <span className="block truncate text-muted">{details.join(" · ")}</span>}
    <span id={id} role="tooltip" style={at ?? undefined} className="pointer-events-none fixed z-40 hidden w-max -translate-y-full max-w-[min(32rem,80vw)] whitespace-normal break-words rounded-lg border border-border-soft bg-panel p-3 text-left text-xs leading-relaxed text-foreground group-hover:block group-focus-within:block">{label}</span>
  </span>;
}
