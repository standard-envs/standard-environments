import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { qaStream } from "./task-qa-client";

const instances: FakeEventSource[] = [];

/** Simulate the browser's permanently closed HTTP error state. */
class FakeEventSource {
  static CLOSED = 2;
  readyState = 0;
  onopen: (() => void) | null = null;
  onerror: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  listeners = new Map<string, () => void>();
  close = vi.fn(() => {
    this.readyState = 2;
  });

  /** Record each connection's replay cursor. */
  constructor(public url: string) {
    instances.push(this);
  }

  /** Save application-level source revocation listeners. */
  addEventListener(name: string, callback: () => void) {
    this.listeners.set(name, callback);
  }
}

beforeEach(() => {
  instances.length = 0;
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FakeEventSource);
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("reopens an HTTP-closed stream at the latest delivered event", () => {
  const received = vi.fn();
  const cleanup = qaStream("session", 3, received, vi.fn());
  instances[0].onmessage?.({
    data: JSON.stringify({
      sequence: 5,
      kind: "text",
      turn_id: "turn",
      payload: {},
    }),
  });
  instances[0].readyState = 2;
  instances[0].onerror?.();
  vi.advanceTimersByTime(2000);
  expect(instances).toHaveLength(2);
  expect(instances[1].url).toContain("after=5");
  cleanup();
  expect(instances[1].close).toHaveBeenCalled();
});

it("stops reconnecting after source revocation or unmount", () => {
  const received = vi.fn();
  const cleanup = qaStream("session", 3, received, vi.fn());
  instances[0].listeners.get("unavailable")?.();
  instances[0].onerror?.();
  vi.advanceTimersByTime(6000);
  expect(instances).toHaveLength(1);
  expect(received).toHaveBeenCalledWith(
    expect.objectContaining({ kind: "unavailable" }),
  );
  cleanup();
});
