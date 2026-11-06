import { type KeyboardEvent, useEffect } from "react";

const FOCUSABLE =
  'a[href], summary, button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/** Keeps Tab and Shift+Tab inside `container`, wrapping at either end. */
export function trapTab(event: KeyboardEvent<HTMLElement>, container: HTMLElement | null): void {
  if (event.key !== "Tab" || !container) return;
  const focusable = Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(/** Exclude controls hidden by themselves or an ancestor. */ (node) => {
    for (let current: HTMLElement | null = node; current && current !== container; current = current.parentElement) {
      if (current.hidden || current.inert || current.getAttribute("aria-hidden") === "true") return false;
      if (current instanceof HTMLDetailsElement && !current.open && !current.querySelector(":scope > summary")?.contains(node)) return false;
      const style = getComputedStyle(current);
      if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") return false;
    }
    return true;
  });
  const first = focusable[0];
  const last = focusable.at(-1);
  if (!first || !last) return;
  const index = focusable.indexOf(document.activeElement as HTMLElement);
  if (event.shiftKey && index <= 0) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && index === focusable.length - 1) {
    event.preventDefault();
    first.focus();
  }
}

/** Returns focus on unmount to whatever held it when the modal mounted. */
export function useRestoreFocus(): void {
  useEffect(() => {
    const opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    return () => opener?.focus();
  }, []);
}
