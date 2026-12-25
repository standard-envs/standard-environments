import { act } from "@testing-library/react";
import { vi } from "vitest";

/** Stand in for the browser's size watcher; the returned call says this element's box changed size. */
export function sizeWatcher() {
  const watched = new Map<Element, () => void>();
  vi.stubGlobal("ResizeObserver", class {
    /** Keep the callback for the test to run. */
    constructor(private readonly changed: () => void) {}
    /** Remember which element was asked for. */
    observe(element: Element) { watched.set(element, this.changed); }
    /** Nothing to stop in a test. */
    disconnect() {}
  });
  return (element: Element) => act(() => watched.get(element)?.());
}
