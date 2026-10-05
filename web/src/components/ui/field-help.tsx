"use client";

/**
 * A "?" beside a form field: what the field does, what to enter and any caveat.
 * Opens on hover or focus, and pins on click for touch.
 */

import { useId, useState } from "react";

export interface FieldHelpProps {
  label: string;
  /** One or two sentences on what the field does. */
  what: string;
  /** The values or range to type, read after "Enter". */
  enter: string;
  note?: string;
  /** Which edge of the "?" the card lines up with; "right" for a last column. */
  align?: "left" | "right";
}

/** The "?" button for one field and the card it shows on hover, focus or click. */
export function FieldHelp({ label, what, enter, note, align = "left" }: FieldHelpProps) {
  const id = useId();
  const [pinned, setPinned] = useState(false);
  return (
    <span className="group relative inline-flex">
      <button
        type="button"
        aria-expanded={pinned}
        aria-describedby={id}
        onClick={(event) => {
          // Safari and Firefox on macOS do not focus a clicked button; blur closes the card.
          event.currentTarget.focus();
          setPinned((open) => !open);
        }}
        onBlur={() => setPinned(false)}
        onKeyDown={(event) => {
          if (event.key === "Escape") event.currentTarget.blur();
        }}
        className="grid size-3.5 cursor-help place-items-center rounded-full border border-border font-sans text-[9px] leading-none text-faint outline-none hover:border-accent hover:text-text focus-visible:border-accent focus-visible:text-text"
      >
        <span aria-hidden="true">?</span>
        <span className="sr-only">About {label}</span>
      </button>
      <span
        id={id}
        role="tooltip"
        className={`${pinned ? "block" : "hidden group-focus-within:block group-hover:block"} absolute top-full z-40 mt-1 w-60 rounded-[var(--radius)] border border-border bg-panel p-2 text-left font-sans text-[11px] font-normal leading-snug text-muted shadow-xl ${align === "right" ? "right-0" : "left-0"}`}
      >
        <span className="block font-medium text-text">{label}</span>
        <span className="mt-0.5 block">{what}</span>
        <span className="mt-1 block">
          <span className="text-faint">Enter </span>
          <span className="text-text">{enter}</span>
        </span>
        {note ? <span className="mt-1 block text-faint">{note}</span> : null}
      </span>
    </span>
  );
}
