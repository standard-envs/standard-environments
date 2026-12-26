"use client";

import Link from "next/link";
import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";

import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** One action in a row's menu; a new action is a new item, never a new button. */
export type RowMenuItem = {
  readonly label: string;
  readonly onSelect?: () => void;
  readonly href?: string;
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
  // Where the open menu sits on screen, under the button's right edge.
  const [place, setPlace] = useState<{ top: number; right: number } | null>(null);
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
      menu.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([disabled])') ?? [],
    );

  /** Measures where the menu goes: under the button's right edge, or above it when the
      space below the button is too short for the menu. */
  function measure() {
    const box = trigger.current?.getBoundingClientRect();
    if (!box) return;
    // Before the first paint the menu has no height yet, so one row per item is assumed.
    const height = menu.current?.offsetHeight || items.length * 28 + 8;
    const below = box.bottom + 4;
    const flip = below + height > window.innerHeight && box.top - 4 - height >= 0;
    // clientWidth, not innerWidth: a fixed `right` is measured inside a classic scrollbar.
    const right = document.documentElement.clientWidth - box.right;
    setPlace({ top: flip ? box.top - 4 - height : below, right });
  }

  /** Opens the menu under the button. */
  function show() {
    measure();
    setOpen(true);
  }

  // Measured again once the menu has painted, with its real height.
  useLayoutEffect(() => {
    if (open) measure();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  useEffect(() => {
    if (!open) return;
    enabledItems()[0]?.focus();
    /** Closes the menu on a press outside the button and menu (the button toggles it). */
    const pressed = (event: Event) => {
      const target = event.target as Node;
      if (!root.current?.contains(target) && !menu.current?.contains(target)) setOpen(false);
    };
    /** A scroll or resize moves the button, so the menu is measured again to follow it. */
    const moved = () => measure();
    /** Closes the menu when focus leaves its items, back onto the button included. */
    const focused = (event: Event) => {
      if (!menu.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", pressed);
    document.addEventListener("focusin", focused);
    window.addEventListener("scroll", moved, true);
    window.addEventListener("resize", moved);
    return () => {
      document.removeEventListener("mousedown", pressed);
      document.removeEventListener("focusin", focused);
      window.removeEventListener("scroll", moved, true);
      window.removeEventListener("resize", moved);
    };
    // `measure` reads refs and sets state only, so the listeners need no other dependency.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  /** What follows the button in tab order, since the menu itself lives on body; none at the end. */
  function afterButton(): HTMLElement | undefined {
    const tabbable = Array.from(
      document.querySelectorAll<HTMLElement>("a[href], button, input, select, textarea, [tabindex]"),
    ).filter((element) => element.tabIndex >= 0 && !element.hasAttribute("disabled"));
    // Review note (PR 890): the portaled items are never picked here, since each menu item
    // has tabIndex -1 and this keeps only tab stops (tabIndex >= 0).
    const at = trigger.current ? tabbable.indexOf(trigger.current) : -1;
    return at < 0 ? undefined : tabbable[at + 1];
  }

  /** Arrow keys walk the items; Escape closes and returns focus to the button; Tab leaves. */
  function onKeyDown(event: KeyboardEvent) {
    if (event.key === "Escape") {
      setOpen(false);
      trigger.current?.focus();
      return;
    }
    if (open && event.key === "Tab") {
      setOpen(false);
      const next = event.shiftKey ? trigger.current : afterButton();
      // The last button on the page lets the browser move focus on, out of the page.
      if (!next) return;
      event.preventDefault();
      next.focus();
      return;
    }
    if (!open || (event.key !== "ArrowDown" && event.key !== "ArrowUp")) return;
    event.preventDefault();
    const list = enabledItems();
    const at = list.indexOf(document.activeElement as HTMLElement);
    const step = event.key === "ArrowDown" ? 1 : -1;
    list[(at + step + list.length) % list.length]?.focus();
  }

  // A row with no action for this caller shows no button at all.
  if (items.length === 0) return null;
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
          if (open) {
            trigger.current?.focus();
            setOpen(false);
          } else show();
        }}
      >
        ⋯
      </Button>
      {/* On document.body, so a card, table or header that clips its overflow never cuts it off. */}
      {open && place ? createPortal(
        <span
          ref={menu}
          id={menuId}
          role="menu"
          aria-label={label}
          style={{ top: place.top, right: place.right }}
          className="fixed z-50 flex min-w-44 flex-col border border-border bg-panel py-1 shadow-xl"
        >
          {items.map((item) => {
            const itemClass = cn(
              "px-3 py-1.5 text-left text-xs hover:bg-elev focus:bg-elev focus:outline-none disabled:opacity-40",
              item.tone === "danger" ? "text-err" : "text-text",
            );
            if (item.href && !item.disabled) {
              return (
                <Link
                  key={item.label}
                  href={item.href}
                  role="menuitem"
                  tabIndex={-1}
                  className={itemClass}
                  onClick={() => setOpen(false)}
                >
                  {item.label}
                </Link>
              );
            }
            return (
              <button
                key={item.label}
                type="button"
                role="menuitem"
                tabIndex={-1}
                disabled={item.disabled}
                className={itemClass}
                onClick={() => {
                  // Focus goes back to the button before the item unmounts, so a dialog the
                  // action opens records the button as the opener to return focus to.
                  trigger.current?.focus();
                  setOpen(false);
                  item.onSelect?.();
                }}
              >
                {item.label}
              </button>
            );
          })}
        </span>,
        document.body,
      ) : null}
    </span>
  );
}
