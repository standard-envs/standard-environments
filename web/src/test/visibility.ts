import { act } from "@testing-library/react";

/** Report the document as *state*, as hiding or showing its tab does, and fire `visibilitychange`. */
export function showDocument(state: DocumentVisibilityState): void {
  act(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
    document.dispatchEvent(new Event("visibilitychange"));
  });
}

/** Give the document back the visibility jsdom reports, for the next test. */
export function resetVisibility(): void {
  Reflect.deleteProperty(document, "visibilityState");
}
