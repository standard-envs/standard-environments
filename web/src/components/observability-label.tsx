"use client";

import { useCallback, useEffect, useId, useRef, useState } from "react";

/** A readable two-line configuration with the complete label available by pointer or keyboard. */
export function ObservabilityLabel({ label, focusable = true }: { label: string; focusable?: boolean }) {
  const id = useId();
  const [name, ...details] = label.split(" · ");
  const ref = useRef<HTMLSpanElement>(null);
  const [at, setAt] = useState<{ left: number; top: number } | null>(null);
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  /** Fix the tooltip above the label in viewport terms, so a scrolling panel cannot clip it. */
  const place = useCallback(() => { const r = ref.current?.getBoundingClientRect(); if (r) setAt({ left: r.left, top: r.top - 8 }); }, []);
  // While shown, the tooltip follows its label through any scroll or resize.
  useEffect(() => {
    if (!hovered && !focused) return;
    place();
    window.addEventListener("scroll", place, true);
    window.addEventListener("resize", place);
    return () => { window.removeEventListener("scroll", place, true); window.removeEventListener("resize", place); };
  }, [hovered, focused, place]);
  return <span ref={ref} className="group relative block min-w-0" tabIndex={focusable ? 0 : undefined} aria-describedby={id} onMouseEnter={() => setHovered(true)} onMouseLeave={() => setHovered(false)} onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}>
    <span className="block truncate font-medium text-foreground">{name}</span>
    {details.length > 0 && <span className="block truncate text-muted">{details.join(" · ")}</span>}
    <span id={id} role="tooltip" style={at ?? undefined} className="pointer-events-none fixed z-40 hidden w-max -translate-y-full max-w-[min(32rem,80vw)] whitespace-normal break-words rounded-lg border border-border-soft bg-panel p-3 text-left text-xs leading-relaxed text-foreground group-hover:block group-focus-within:block">{label}</span>
  </span>;
}
