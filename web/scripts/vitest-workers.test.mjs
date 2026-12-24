// @vitest-environment node
import os, { availableParallelism } from "node:os";
import { syncBuiltinESMExports } from "node:module";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { afterEach, expect, it } from "vitest";
import { resolveConfig } from "vitest/node";

const CONFIG = resolve(dirname(fileURLToPath(import.meta.url)), "..", "vitest.config.mts");
const realParallelism = availableParallelism;
const WORKER_VARS = ["VITEST_MAX_WORKERS", "GE_TEST_MAX_LANES"];
const realEnv = WORKER_VARS.map((name) => process.env[name]);

/** Set the variable *name* to *value*, or delete it when *value* is undefined. */
function setEnv(name, value) {
  if (value === undefined) delete process.env[name];
  else process.env[name] = value;
}

afterEach(() => {
  os.availableParallelism = realParallelism;
  syncBuiltinESMExports();
  WORKER_VARS.forEach((name, index) => setEnv(name, realEnv[index]));
});

// One config load a test: eight loads under one 5 s limit timed out on a busy machine.
it.each([
  // threads, watch, VITEST_MAX_WORKERS, GE_TEST_MAX_LANES, workers
  [4, false, undefined, undefined, 1],
  [3, false, undefined, undefined, 1],
  [2, false, undefined, undefined, 1],
  [8, false, undefined, undefined, 7],
  [18, true, undefined, undefined, 9],
  [32, false, undefined, undefined, 16],
  [32, true, undefined, undefined, 16],
  // vitest itself reads VITEST_MAX_WORKERS (resolveTestConfig) and it wins over maxWorkers,
  // so vitest.config.mts need not read it for this row or the last one.
  [4, false, "2", undefined, 2],
  [32, false, undefined, "2", 2],
  [8, false, undefined, "2", 2],
  [8, false, undefined, "10", 7],
  [4, false, undefined, "4", 1],
  [32, false, undefined, "many", 16],
  [32, false, undefined, "0", 16],
  [32, false, "3", "2", 3],
])("on %i threads (watch %s, VITEST_MAX_WORKERS %s, GE_TEST_MAX_LANES %s) runs %i workers", async (threads, watch, requested, lanes, workers) => {
  os.availableParallelism = () => threads;
  syncBuiltinESMExports();
  setEnv("VITEST_MAX_WORKERS", requested);
  setEnv("GE_TEST_MAX_LANES", lanes);
  const { test } = await resolveConfig({ watch, config: CONFIG });
  expect(test.maxWorkers).toBe(workers);
});
