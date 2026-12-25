import { createRequire } from "node:module";
import { afterEach, describe, expect, it, vi } from "vitest";

const require = createRequire(import.meta.url);

/** Xterm's platform defaults under the process shim Next's browser build supplies. */
describe("xterm platform under Next's process shim", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
  });

  /** A Mac browser user agent is detected as a Mac, not as Node. */
  it("recognises a Mac user agent as a Mac", () => {
    stubMacBrowser();
    const { Terminal } = loadCommonJs();
    expect(new Terminal().options.rightClickSelectsWord).toBe(true);
  });

  /** The ESM build Next resolves takes the same Mac condition. */
  it("recognises a Mac user agent in the ESM build", async () => {
    stubMacBrowser();
    // @ts-expect-error the package ships types only for its root entry.
    const { Terminal } = await import("@xterm/xterm/lib/xterm.mjs");
    expect(new Terminal().options.rightClickSelectsWord).toBe(true);
  });

  /** Real Node without navigator stays Node, not a Mac browser. */
  it("keeps Node with no navigator as Node", () => {
    stubNode(undefined);
    const { Terminal } = loadCommonJs();
    expect(new Terminal().options.rightClickSelectsWord).toBe(false);
  });

  /** Node 21 and later exposes navigator.userAgent as Node.js/x, still Node. */
  it("keeps Node with a Node.js user agent as Node", () => {
    stubNode({
      userAgent: "Node.js/21.0.0",
      platform: "MacIntel",
      language: "en-US",
      maxTouchPoints: 0,
    });
    const { Terminal } = loadCommonJs();
    expect(new Terminal().options.rightClickSelectsWord).toBe(false);
  });
});

/** Load the root CJS build fresh, so its module-level platform check sees this test's globals. */
function loadCommonJs(): typeof import("@xterm/xterm") {
  const entry = require.resolve("@xterm/xterm");
  delete require.cache[entry];
  return require("@xterm/xterm");
}

/** Put Next's browser process shim and a Mac navigator in place, then import fresh. */
function stubMacBrowser(): void {
  const nextProcess = createRequire(import.meta.url)("next/dist/compiled/process");
  stubPlatform(nextProcess, {
    userAgent:
      "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36",
    platform: "MacIntel",
    language: "en-US",
    maxTouchPoints: 0,
  });
}

/** Put a Node process and the given navigator in place, then import fresh. */
function stubNode(navigator: object | undefined): void {
  stubPlatform({ title: "node", platform: "linux", env: {} }, navigator);
}

/** Stub `process` and `navigator` so the next import reads them. */
function stubPlatform(process: object, navigator: object | undefined): void {
  vi.stubGlobal("process", process);
  vi.stubGlobal("navigator", navigator);
  vi.resetModules();
}
