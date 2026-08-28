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
});
