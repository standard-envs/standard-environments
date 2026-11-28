// @vitest-environment node
import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, it } from "vitest";

const WEB = resolve(dirname(fileURLToPath(import.meta.url)), "..");

// Resolves the real vitest config in a child Node, once per [machine threads, watch mode, VITEST_MAX_WORKERS] case.
const PROBE = `
import os from "node:os";
import { syncBuiltinESMExports } from "node:module";
const { resolveConfig } = await import("vitest/node");
const found = [];
for (const [threads, watch, requested] of JSON.parse(process.argv[1])) {
  os.availableParallelism = () => threads;
  syncBuiltinESMExports();
  if (requested === null) delete process.env.VITEST_MAX_WORKERS;
  else process.env.VITEST_MAX_WORKERS = requested;
  const { test } = await resolveConfig({ watch, config: "vitest.config.mts" });
  found.push(test.maxWorkers);
}
process.stdout.write(JSON.stringify(found));
process.exit(0);
`;

/** The worker count vitest uses in each case. */
function workersFor(cases) {
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", PROBE, JSON.stringify(cases)], { cwd: WEB, encoding: "utf8" });
  expect(child.status, child.stderr).toBe(0);
  return JSON.parse(child.stdout);
}

it("limits `vitest run` to 16 workers on 32 threads or more, and keeps vitest's default below that", () => {
  expect(workersFor([[64, false, null], [32, false, null], [31, false, null], [12, false, null]])).toEqual([16, 16, 30, 11]);
});

it("never raises watch mode's default of half the threads", () => {
  expect(workersFor([[32, true, null], [31, true, null], [18, true, null]])).toEqual([16, 15, 9]);
});

it("still lets VITEST_MAX_WORKERS, which vitest applies itself, set a count over the limit", () => {
  expect(workersFor([[32, false, "24"], [8, false, "3"]])).toEqual([24, 3]);
});
