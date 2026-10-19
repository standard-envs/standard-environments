import path from "node:path";

import { afterEach, expect, it, vi } from "vitest";

import nextConfig from "../next.config";

it("anchors the Turbopack root to the repository rather than process cwd", () => {
  const repository = path.resolve(process.cwd(), "..");
  expect(nextConfig.turbopack?.root).toBe(repository);
});

afterEach(() => vi.unstubAllEnvs());

it("builds a standalone server only when the hosted image asks for one", async () => {
  expect(nextConfig.output).toBeUndefined();
  vi.stubEnv("GE_WEB_STANDALONE", "1");
  vi.resetModules();
  const hosted = (await import("../next.config")).default;
  expect(hosted.output).toBe("standalone");
});

it("resolves shared Zero builders and every exported subpath to the web runtime", () => {
  const aliases = nextConfig.turbopack?.resolveAlias;
  const canonicalRoot = "./node_modules/@rocicorp/zero";
  expect(aliases?.["@rocicorp/zero"]).toBe(`${canonicalRoot}/out/zero/src/zero.js`);
  expect(aliases?.["@rocicorp/zero/react"]).toBe(`${canonicalRoot}/out/zero/src/react.js`);
  expect(Object.values(aliases ?? {})).toEqual(expect.arrayContaining([
    `${canonicalRoot}/out/zero/src/bindings.js`,
    `${canonicalRoot}/out/zero/src/server.js`,
  ]));
});
