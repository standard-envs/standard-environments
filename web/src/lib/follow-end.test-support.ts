import { act } from "@testing-library/react";
import { vi } from "vitest";

// Review note: a test helper sits beside its code in this repo, as `live-events.test-support.tsx` does.
/** Lay out what jsdom cannot: *box* shows its clientHeight px, and what it follows ends *below*() px above its content's end. */
export function boxLayout(box: HTMLElement, below: (element: Element) => number = () => 0) {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(/** One shape for every element: the box's top is read, and the followed element's bottom. */ function (this: HTMLElement) {
    return { top: 0, bottom: this === box ? box.clientHeight : box.scrollHeight - below(this) - box.scrollTop } as DOMRect;
  });
}

/** Stand in for the browser's size watcher; the returned call says this element's box changed size. */
export function sizeWatcher() {
  const watched = new Map<Element, () => void>();
  vi.stubGlobal("ResizeObserver", /** Records what is watched; measures nothing. */ class {
    /** Keep the callback for the test to run. */
    constructor(private readonly changed: () => void) {}
    /** Remember which element was asked for. */
    observe(element: Element) { watched.set(element, this.changed); }
    /** Nothing to stop in a test. */
    disconnect() {}
  });
  return /** Say *element*'s box changed size. */ (element: Element) => act(() => watched.get(element)?.());
}
