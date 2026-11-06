"use client";

/**
 * A "?" beside a form field: what the field does, what to enter and any caveat.
 * Opens on hover or focus and pins on click; a second click or Escape closes it.
 */

import { useEffect, useId, useState } from "react";

export interface FieldHelpProps {
  label: string;
  /** One or two sentences on what the field does. */
  what: string;
  /** The values or range to type, read after "Enter"; a header or label with nothing to type has none. */
  enter?: string;
  note?: string;
  /** Which edge of the "?" the card lines up with; "right" for a last column. */
  align?: "left" | "right";
}

/** The "?" button for one field and the card it shows on hover, focus or click. */
export function FieldHelp({ label, what, enter, note, align = "left" }: FieldHelpProps) {
  const id = useId();
  // Each reason the card is open; dismissing clears all three until a new hover or focus.
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [pinned, setPinned] = useState(false);
  const open = hovered || focused || pinned;

  useEffect(() => {
    if (!open) return;
    /** Closes the card on Escape, wherever the keyboard focus is. */
    function onKeyDown(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      setHovered(false);
      setFocused(false);
      setPinned(false);
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [open]);

  return (
    <span
      className="relative inline-flex"
      onMouseEnter={() => setHovered(true)}
      onMouseLeave={() => setHovered(false)}
    >
      <button
        type="button"
        aria-expanded={open}
        aria-describedby={id}
        onFocus={() => setFocused(true)}
        onBlur={() => {
          setFocused(false);
          setPinned(false);
        }}
        onClick={(event) => {
          // Safari and Firefox on macOS do not focus a clicked button; blur closes the card.
          event.currentTarget.focus();
          if (pinned) {
            setHovered(false);
            setFocused(false);
          }
          setPinned(!pinned);
        }}
        className="grid size-3.5 cursor-help place-items-center rounded-full border border-border font-sans text-[9px] leading-none text-faint outline-none hover:border-accent hover:text-text focus-visible:border-accent focus-visible:text-text"
      >
        <span aria-hidden="true">?</span>
        <span className="sr-only">About {label}</span>
      </button>
      {/* Padding, not a margin, joins the card to the button so the pointer can move onto it. */}
      <span
        id={id}
        role="tooltip"
        className={`${open ? "block" : "hidden"} absolute top-full z-40 pt-1 ${align === "right" ? "right-0" : "left-0"}`}
      >
        <span className="block w-60 rounded-[var(--radius)] border border-border bg-panel p-2 text-left font-sans text-[11px] font-normal leading-snug text-muted shadow-xl">
          <span className="block font-medium text-text">{label}</span>
          <span className="mt-0.5 block">{what}</span>
          {enter ? (
            <span className="mt-1 block">
              <span className="text-faint">Enter </span>
              <span className="text-text">{enter}</span>
            </span>
          ) : null}
          {note ? <span className="mt-1 block text-faint">{note}</span> : null}
        </span>
      </span>
    </span>
  );
}
