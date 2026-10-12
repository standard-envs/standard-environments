"use client";

import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** One action in a row's menu; a new action is a new item, never a new button. */
export type RowMenuItem = {
  readonly label: string;
  readonly onSelect: () => void;
  readonly tone?: "danger";
  readonly disabled?: boolean;
};

/** A row's `⋯` button opening its actions as a menu: arrows move, Escape closes. */
export function RowMenu({
  label,
  items,
  disabled = false,
}: {
  label: string;
  items: readonly RowMenuItem[];
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  // A lock that arrives while the menu is open closes it, so no action outlives it.
  const [wasDisabled, setWasDisabled] = useState(disabled);
  if (disabled !== wasDisabled) {
    setWasDisabled(disabled);
    if (disabled) setOpen(false);
  }
  const root = useRef<HTMLSpanElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLSpanElement>(null);
  const menuId = useId();

  /** The menu's enabled items, in order, for keyboard focus. */
  const enabledItems = () =>
    Array.from(
      root.current?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]:not([disabled])') ?? [],
    );

  useEffect(() => {
    if (!open) return;
    enabledItems()[0]?.focus();
    /** Closes the menu on a press outside the button and menu (the button toggles it). */
    const pressed = (event: Event) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    };
    /** Closes the menu when focus leaves its items, back onto the button included. */
    const focused = (event: Event) => {
      if (!menu.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", pressed);
    document.addEventListener("focusin", focused);
    return () => {
      document.removeEventListener("mousedown", pressed);
      document.removeEventListener("focusin", focused);
    };
  }, [open]);

  /** Arrow keys walk the items; Escape closes and returns focus to the button. */
  function onKeyDown(event: KeyboardEvent) {
    if (event.key === "Escape") {
      setOpen(false);
      trigger.current?.focus();
      return;
    }
    if (!open || (event.key !== "ArrowDown" && event.key !== "ArrowUp")) return;
    event.preventDefault();
    const list = enabledItems();
    const at = list.indexOf(document.activeElement as HTMLButtonElement);
    const step = event.key === "ArrowDown" ? 1 : -1;
    list[(at + step + list.length) % list.length]?.focus();
  }

  return (
    <span ref={root} className="relative inline-flex" onKeyDown={onKeyDown}>
      <Button
        ref={trigger}
        size="sm"
        variant="ghost"
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-controls={open ? menuId : undefined}
        disabled={disabled}
        // A press keeps focus where it is, so only the click toggles the menu.
        onMouseDown={(event) => event.preventDefault()}
        onClick={() => {
          // Closing by the button hands focus back to it, as Escape does.
          if (open) trigger.current?.focus();
          setOpen(!open);
        }}
      >
        ⋯
      </Button>
      {open ? (
        <span
          ref={menu}
          id={menuId}
          role="menu"
          aria-label={label}
          className="absolute right-0 top-full z-20 mt-1 flex min-w-44 flex-col border border-border bg-panel py-1 shadow-xl"
        >
          {items.map((item) => (
            <button
              key={item.label}
              type="button"
              role="menuitem"
              tabIndex={-1}
              disabled={item.disabled}
              className={cn(
                "px-3 py-1.5 text-left text-xs hover:bg-elev focus:bg-elev focus:outline-none disabled:opacity-40",
                item.tone === "danger" ? "text-err" : "text-text",
              )}
              onClick={() => {
                setOpen(false);
                item.onSelect();
              }}
            >
              {item.label}
            </button>
          ))}
        </span>
      ) : null}
    </span>
  );
}
