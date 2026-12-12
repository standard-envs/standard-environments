import { vi } from "vitest";

import { startNavigation } from "@/lib/page-reads";

import { outsideAct } from "./events";

/** The JSON bodies the page sent with `navigator.sendBeacon` since the test began, in order. */
export function beacons(): Record<string, unknown>[] {
  return vi.mocked(navigator.sendBeacon).mock.calls.map(([, body]) => JSON.parse(body as string));
}

/** The `read_fallback` beacons sent since the test began, each as `read: reason`. */
export function fallbacks(): string[] {
  return beacons().filter((body) => body.kind === "fallback").map((body) => `${body.read}: ${body.reason}`);
}

/** The `page_load` beacons sent since the test began. */
export function loads(): Record<string, unknown>[] {
  return beacons().filter((body) => body.kind === "load");
}

/** Resolve once the page has sent *count* `page_load` beacons, checked now and at each beacon it sends. */
export function loadsSent(count: number): Promise<void> {
  return outsideAct(new Promise<void>((resolve) => {
    /** Stop waiting once enough have gone. */
    const check = () => { if (loads().length >= count) resolve(); };
    vi.mocked(navigator.sendBeacon).mockImplementation(/** Send, then check once the call is recorded. */ () => { queueMicrotask(check); return true; });
    check();
  }));
}

let visits = 0;

/** Put the document at *url* as a page view no earlier test in the file has already marked. */
export function visitFresh(url: string): void {
  window.history.pushState({}, "", `/fresh-${visits += 1}`);
  startNavigation();
  window.history.pushState({}, "", url);
}
