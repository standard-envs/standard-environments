import "@testing-library/jest-dom/vitest";

import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

class ResizeObserverMock implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

globalThis.ResizeObserver = ResizeObserverMock;

// Testing Library does not auto-clean without globals; unmounting between
// tests keeps `screen` queries from matching a previous test's tree.
afterEach(() => {
  cleanup();
  // The launcher keeps its picks in session storage, so one test's picks never open the next one's form.
  globalThis.sessionStorage?.clear();
});
