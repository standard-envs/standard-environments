import { vi } from "vitest";

import { startNavigation } from "@/lib/page-reads";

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

let visits = 0;

/** Put the document at *url* as a page view no earlier test in the file has already marked. */
export function visitFresh(url: string): void {
  window.history.pushState({}, "", `/fresh-${visits += 1}`);
  startNavigation();
  window.history.pushState({}, "", url);
}
