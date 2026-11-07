import { Zero } from "@rocicorp/zero";
import { expect, it } from "vitest";

import { schema } from "../../../services/zero/src/schema";
import { queries } from "../../../services/zero/src/queries";

const RESOURCE_ID = "00000000-0000-4000-8000-000000000001";

it("materializes shared task and trial queries with the real browser Zero runtime", async () => {
  const zero = new Zero({ schema, userID: "runtime-regression", context: { userId: "runtime-regression" }, cacheURL: null, kvStore: "mem" });
  try {
    const task = zero.materialize(queries.tasks.display({ taskId: RESOURCE_ID }), { ttl: 0 });
    const trial = zero.materialize(queries.trials.display({ trialId: RESOURCE_ID, artifactPath: "agent/trajectory.json" }), { ttl: 0 });
    const preload = zero.preload(queries.trials.display({ trialId: RESOURCE_ID, artifactPath: "agent/trajectory.json" }), { ttl: 0 });
    expect(task.data).toBeUndefined();
    expect(trial.data).toBeUndefined();
    preload.cleanup();
    task.destroy();
    trial.destroy();
  } finally {
    await zero.close();
  }
});
