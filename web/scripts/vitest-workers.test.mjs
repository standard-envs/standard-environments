// @vitest-environment node
import os, { availableParallelism } from "node:os";
import { syncBuiltinESMExports } from "node:module";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, expect, it } from "vitest";
import { resolveConfig } from "vitest/node";

const CONFIG = resolve(dirname(fileURLToPath(import.meta.url)), "..", "vitest.config.mts");
const realParallelism = availableParallelism;
const realEnv = process.env.VITEST_MAX_WORKERS;

afterEach(() => {
  os.availableParallelism = realParallelism;
  syncBuiltinESMExports();
  if (realEnv === undefined) delete process.env.VITEST_MAX_WORKERS;
  else process.env.VITEST_MAX_WORKERS = realEnv;
});

/** Resolve the real vitest config with mocked `availableParallelism` and optional `VITEST_MAX_WORKERS`. */
async function workersFor(cases) {
  const found = [];
  for (const [threads, watch, requested] of cases) {
    os.availableParallelism = () => threads;
    syncBuiltinESMExports();
    if (requested === null) delete process.env.VITEST_MAX_WORKERS;
    else process.env.VITEST_MAX_WORKERS = requested;
    const { test } = await resolveConfig({ watch, config: CONFIG });
    found.push(test.maxWorkers);
  }
  return found;
}

it("pins <=4 cores to 1 worker, keeps 8 at vitest's default, caps >=32 at 16, and honors VITEST_MAX_WORKERS", async () => {
  expect(
    await workersFor([
      [4, false, null],
      [3, false, null],
      [2, false, null],
      [8, false, null],
      [18, true, null],
      [32, false, null],
      [32, true, null],
      [4, false, "2"],
    ]),
  ).toEqual([1, 1, 1, 7, 9, 16, 16, 2]);
});
