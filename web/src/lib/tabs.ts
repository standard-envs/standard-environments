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

/** Move focus along a `role="tablist"` with the arrow, Home and End keys, wrapping at either end.
 * Selecting stays with Enter, Space or a click, and a modified key stays the browser's. */
export function tabListKeyDown(event: KeyboardEvent<HTMLElement>) {
  if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  const tabs = [...event.currentTarget.querySelectorAll<HTMLElement>('[role="tab"]')];
  const at = tabs.indexOf(event.target as HTMLElement);
  const next = { ArrowLeft: at - 1 + tabs.length, ArrowRight: at + 1, Home: 0, End: tabs.length - 1 }[event.key];
  if (at < 0 || next === undefined) return;
  event.preventDefault();
  tabs[next % tabs.length]!.focus();
}
