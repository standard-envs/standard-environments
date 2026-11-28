// @vitest-environment node
import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { expect, it } from "vitest";

const WEB = resolve(dirname(fileURLToPath(import.meta.url)), "..");

// Resolves the real vitest config in a child Node, once per [machine threads, VITEST_MAX_WORKERS] case.
const PROBE = `
import os from "node:os";
import { syncBuiltinESMExports } from "node:module";
const { resolveConfig } = await import("vitest/node");
const found = [];
for (const [threads, requested] of JSON.parse(process.argv[1])) {
  os.availableParallelism = () => threads;
  syncBuiltinESMExports();
  if (requested === null) delete process.env.VITEST_MAX_WORKERS;
  else process.env.VITEST_MAX_WORKERS = requested;
  const { test } = await resolveConfig({ watch: false, config: "vitest.config.mts" });
  found.push(test.maxWorkers);
}
process.stdout.write(JSON.stringify(found));
process.exit(0);
`;

/** The worker count a `vitest run` uses in each case. */
function workersFor(cases) {
  const child = spawnSync(process.execPath, ["--input-type=module", "-e", PROBE, JSON.stringify(cases)], { cwd: WEB, encoding: "utf8" });
  expect(child.status, child.stderr).toBe(0);
  return JSON.parse(child.stdout);
}

it("runs at most 16 workers, keeping vitest's default of one under the thread count below that", () => {
  expect(workersFor([[32, null], [18, null], [17, null], [12, null]])).toEqual([16, 16, 16, 11]);
});

it("keeps a requested VITEST_MAX_WORKERS over the limit", () => {
  expect(workersFor([[32, "24"], [8, "3"]])).toEqual([24, 3]);
});
