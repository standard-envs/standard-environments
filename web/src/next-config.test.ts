import path from "node:path";

import { expect, it } from "vitest";

import nextConfig from "../next.config";

it("anchors the Turbopack root to the repository rather than process cwd", () => {
  const repository = path.resolve(process.cwd(), "..");
  expect(nextConfig.turbopack?.root).toBe(repository);
});
