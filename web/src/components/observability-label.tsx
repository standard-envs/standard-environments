"use client";

import { useId } from "react";

/** A readable two-line configuration with the complete label available by pointer or keyboard. */
export function ObservabilityLabel({ label, focusable = true }: { label: string; focusable?: boolean }) {
  const id = useId();
  const [name, ...details] = label.split(" · ");
  return <span className="group relative block min-w-0" tabIndex={focusable ? 0 : undefined} aria-describedby={id}>
    <span className="block truncate font-medium text-foreground">{name}</span>
    {details.length > 0 && <span className="block truncate text-muted">{details.join(" · ")}</span>}
    <span id={id} role="tooltip" className="pointer-events-none absolute bottom-full left-0 z-40 mb-2 hidden w-max max-w-[min(32rem,80vw)] whitespace-normal break-words rounded-lg border border-border-soft bg-panel p-3 text-left text-xs leading-relaxed text-foreground group-hover:block group-focus-within:block">{label}</span>
  </span>;
}
