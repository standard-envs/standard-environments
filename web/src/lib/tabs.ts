import type { KeyboardEvent } from "react";

import { cn } from "@/lib/utils";

/** A section name drawn as a pill: bold picked or not, so a choice never shifts its neighbours. */
export function pillTabClass(selected: boolean) {
  return cn(
    "border font-bold transition-colors",
    selected ? "border-accent bg-accent-dim text-accent" : "border-transparent text-muted hover:bg-elev hover:text-text",
  );
}

/** A section name over a rule: bold picked or not, with the accent underline on the picked one. */
export function underlineTabClass(selected: boolean) {
  return cn("border-b-2 font-bold", selected ? "border-accent text-accent" : "border-transparent text-muted hover:text-text");
}

/** The tabs of a strip, in order. */
function tabsIn(strip: EventTarget) {
  return [...(strip as HTMLElement).querySelectorAll<HTMLElement>('[role="tab"]')];
}

/** Give one tab the strip's only Tab stop. */
function giveTabStop(tabs: HTMLElement[], stop: EventTarget | undefined) {
  for (const tab of tabs) tab.tabIndex = tab === stop ? 0 : -1;
}

/** Keep the Tab stop on the focused tab, so one Tab or Shift+Tab leaves the strip. */
function followFocus(event: FocusEvent) {
  const tabs = tabsIn(event.currentTarget!);
  // The strip can take focus itself, which leaves the stop where it was.
  if (tabs.includes(event.target as HTMLElement)) giveTabStop(tabs, event.target!);
}

/** Once focus is out of the strip, hand the Tab stop back to the selected tab, or the first. */
function restTabStop(event: FocusEvent) {
  const strip = event.currentTarget as HTMLElement;
  // A window switch blurs the tab without moving focus off it.
  // No instanceof guard (PR 5337 review): a focus event's relatedTarget is an element or null.
  if (strip.contains(event.relatedTarget as Node | null) || event.target === document.activeElement) return;
  const tabs = tabsIn(strip);
  giveTabStop(tabs, tabs.find(/** Pick the selected tab. */ (tab) => tab.getAttribute("aria-selected") === "true") ?? tabs[0]);
}

/** Move focus along a `role="tablist"` with the arrow, Home and End keys, wrapping at either end.
 * Selecting stays with Enter, Space or a click, and a modified key stays the browser's. */
export function tabListKeyDown(event: KeyboardEvent<HTMLElement>) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const strip = event.currentTarget;
  const tabs = tabsIn(strip);
  const at = tabs.indexOf(event.target as HTMLElement);
  const next = { ArrowLeft: at - 1 + tabs.length, ArrowRight: at + 1, Home: 0, End: tabs.length - 1 }[event.key];
  if (at < 0 || next === undefined) return;
  event.preventDefault();
  // The browser keeps one copy of each listener, however many keys are pressed.
  strip.addEventListener("focusin", followFocus);
  strip.addEventListener("focusout", restTabStop);
  tabs[next % tabs.length]!.focus();
}
