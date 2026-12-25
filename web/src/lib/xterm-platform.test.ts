import { createRequire } from "node:module";
import { afterEach, describe, expect, it, vi } from "vitest";

/** Xterm's platform defaults under the process shim Next's browser build supplies. */
describe("xterm platform under Next's process shim", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
  });

  /** A Mac browser user agent is detected as a Mac, not as Node. */
  it("recognises a Mac user agent as a Mac", async () => {
    stubMacBrowser();
    const { Terminal } = await import("@xterm/xterm");
    expect(new Terminal().options.rightClickSelectsWord).toBe(true);
  });

  /** The ESM build Next resolves takes the same Mac condition. */
  it("recognises a Mac user agent in the ESM build", async () => {
    stubMacBrowser();
    // @ts-expect-error the package ships types only for its root entry.
    const { Terminal } = await import("@xterm/xterm/lib/xterm.mjs");
    expect(new Terminal().options.rightClickSelectsWord).toBe(true);
  });
});

/** Put Next's browser process shim and a Mac navigator in place, then import fresh. */
function stubMacBrowser(): void {
  const nextProcess = createRequire(import.meta.url)("next/dist/compiled/process");
  vi.stubGlobal("process", nextProcess);
  vi.stubGlobal("navigator", {
    userAgent:
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36",
    platform: "MacIntel",
    language: "en-US",
    maxTouchPoints: 0,
  });
  vi.resetModules();
}
