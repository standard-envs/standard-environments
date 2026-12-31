import "@testing-library/jest-dom/vitest";

import { cleanup, configure } from "@testing-library/react";
import { afterEach, beforeEach, vi } from "vitest";

import { clearPendingWrites } from "@/lib/pending-writes";

// 2026-12-23 STA-1523: a first mount's wait needed up to 2.6 s on a core shared with two busy loops; the default is 1 s.
configure({ asyncUtilTimeout: 3000 });

class ResizeObserverMock implements ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}

globalThis.ResizeObserver = ResizeObserverMock;

// jsdom has no idle callback, so the benchmark pages would load every tab's code 200 ms into whichever test is running.
globalThis.requestIdleCallback = () => 0;

// jsdom's screen is fixed at 1024 px, below the desktop width; without matchMedia components take their desktop layout,
// and a test of a narrow one stubs it.
Reflect.deleteProperty(globalThis, "matchMedia");

// jsdom has no sendBeacon, which the page-read beacons use; a fresh stub each test keeps them out of every fetch stub.
beforeEach(() => {
  if (typeof navigator !== "undefined") Object.defineProperty(navigator, "sendBeacon", { configurable: true, writable: true, value: vi.fn(() => true) });
});

// Testing Library does not auto-clean without globals; unmounting between
// tests keeps `screen` queries from matching a previous test's tree.
afterEach(() => {
  cleanup();
  // A write's one shot is module state; one test's answer never shadows the next one's rows.
  clearPendingWrites();
  // The launcher keeps its picks in session storage, so one test's picks never open the next one's form.
  globalThis.sessionStorage?.clear();
});
